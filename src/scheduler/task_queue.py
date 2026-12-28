import datetime
import time
import uuid
from collections import deque
from croniter import croniter

from ok import Logger


from src.scheduler.task_status import (
    InteractionResult,
    TaskStatus,
)

# TaskRestartRequested 定义在 SGBaseTask 所在模块，
# 只做异常类型的引用，不会形成循环 import。
from src.sg.tasks.SGBaseTask import TaskRestartRequested

logger = Logger.get_logger(__name__)


class TaskFactory:
    """
    任务工厂。

    =========================================================
    关键字段
    =========================================================
    count                 总提交次数，0 = 无限
    max_active            占军队队列型任务同时 IN_PROGRESS 的上限
    requires_march_queue  该任务类型是否占用游戏军队队列
    next_trigger_delay    下一个同类任务的触发延迟（秒）
                          - 0      → 本任务完成时立即触发下一个
                          - 86400  → 本任务完成后 24h 触发下一个
    one_shot              一次性任务：整个工厂只建 1 个实例，
                          终态后按剩余次数自重排，不走 _create_follower
    cron                  定时任务 cron 表达式：trigger_time 由 cron 计算
                          下一次触发点，与 next_trigger_delay 互斥
    type_id               任务类型标记（task_config.json 定义段 id），
                          耗时统计按它聚合；None = 未配置（不参与统计）
    estimated_seconds     任务预估处理时间（定义段预留字段，秒）
    machine/package/user_id  所属链标记（machines[].name / apps[].package /
                          users[].user_id）。多 user 轮转调度（5.5）按它
                          区分各 user 的任务；单链场景默认 0/None。
                          随 create 下发到任务实例。

    =========================================================
    建立策略（配合 TaskQueue）
    =========================================================
    - 初始：TaskQueue 按下面的"初始数量"建第一批任务
        占军队队列型：min(max_active, count)，count=0 时取 max_active
        非占用型   ：1
    - 后续：每有一个任务 SUCCESS，立即建下一个同类任务，
            触发时间 = 本任务完成时间 + next_trigger_delay
    =========================================================
    """

    def __init__(
        self,
        task_class,
        count=1,
        max_active=1,
        requires_march_queue=False,
        next_trigger_delay=0.0,
        kwargs=None,
        name_prefix=None,
        one_shot=False,
        cron=None,
        type_id=None,
        estimated_seconds=0.0,
        machine=None,
        package=None,
        user_id=0,
        max_failures=0,
    ):
        self.task_class = task_class
        self.count = count
        self.max_active = max_active
        self.requires_march_queue = requires_march_queue
        self.next_trigger_delay = next_trigger_delay
        self.kwargs = kwargs or {}
        self.name_prefix = name_prefix or task_class.__name__
        self.one_shot = bool(one_shot)
        self.cron = cron
        self.type_id = type_id
        self.estimated_seconds = float(estimated_seconds or 0)
        self.machine = machine
        self.package = package
        self.user_id = user_id
        self.exhausted = False
        self.submitted = 0        # 已 create 的任务实例数（原语义）
        self.finished_count = 0   # 单实例复用型已消耗的执行次数
        self.initial_filled = False
        self.key = uuid.uuid4().hex[:8]
        self.max_failures = int(max_failures or 0)
        self.failed_count = 0

    def _effective_max_failures(self, queue_limit=None):
        """
        失败次数上限解析：工厂级 > 0 用工厂级，否则用队列级。
        两者都 <= 0 表示不限失败次数（现行为）。
        """
        if self.max_failures > 0:
            return self.max_failures
        if queue_limit and queue_limit > 0:
            return int(queue_limit)
        return 0

    def _check_failures(self, queue_limit=None):
        """
        任务失败终态后调用：累计 failed_count，达到有效上限即标
        exhausted——剩余 count 作废，can_submit_more() 转 False，
        all_done() 借此收敛（不引入新的收敛路径）。

        返回 True 表示本次刚好触发 exhaustion（日志用）。
        one_shot / cron 工厂不调用本方法：它们失败也消耗次数，
        由 finished_count 收敛，叠加失败计数会双重点火。
        """
        self.failed_count += 1
        limit = self._effective_max_failures(queue_limit)
        if limit <= 0 or self.failed_count < limit:
            return False
        self.exhausted = True
        logger.info(
            f"TaskFactory fail limit: {self.name_prefix} "
            f"失败 {self.failed_count}/{limit} 次，停止补建该类型，"
            f"剩余次数作废 (submitted={self.submitted}/{self.count})"
        )
        return True

    def can_submit_more(self):
        """
        是否还能继续提交新任务（只看 count 上限与 exhausted 标记）。

        submitted：已 create 的任务实例数（原语义，所有工厂一致）。
        finished_count：已消耗的执行次数，仅单实例复用型（one_shot /
        cron）使用——它们复用同一个实例，不产生新 create，每执行完
        一次终态 +1；submitted == count 只说明实例已建，不代表次数
        用完，因此单实例复用型以 finished_count 判断收敛。
        """
        if self.exhausted:
            return False
        if self.one_shot or self.cron:
            return self.finished_count < max(1,self.count)
        if self.count > 0 and self.submitted >= self.count:
            return False
        return True

    def create(self, executor, app, scene):
        """
        创建一个具体任务实例。
        流程：
          1. 用 executor / app 构造任务对象
          2. 调用 after_init，完成 config 加载和 scene 绑定
          3. 把 kwargs 中的属性逐个 setattr 到任务上
          4. 如果 kwargs 没显式设置 next_trigger_delay，用工厂的
          5. 递增 submitted 并给任务一个可读名字
          6. 打上 factory_key，方便 TaskQueue 按工厂分组；
             链标记（user_id/package/machine）一并下发，轮转调度
             与日志按它区分各 user 的任务。
        """
        task = self.task_class(executor=executor, app=app)
        task.after_init(executor=executor, scene=scene)


        for k, v in self.kwargs.items():
            setattr(task, k, v)
            setattr(task.extra_config, k, v)

        # 并发上限注入任务实例（kwargs 显式设置时以 kwargs 为准）。
        # RallyConfig.select_team 依据它决定是否切换省体力队伍：
        # 并发=1 选队，并发>1 跳过（省体力队伍只有一支，多路共用会冲突）。
        if "max_active" not in self.kwargs:
            task.max_active = self.max_active

        # 工厂级别的 next_trigger_delay 覆盖任务默认值，
        # 但如果用户通过 kwargs 显式设了就不覆盖
        if "next_trigger_delay" not in self.kwargs:
            task.next_trigger_delay = self.next_trigger_delay

        self.submitted += 1
        task.name = f"{self.name_prefix} #{self.submitted}"
        task.factory_key = self.key
        task.type_id = self.type_id
        task.machine = self.machine
        task.package = self.package
        task.user_id = self.user_id
        return task


class TaskQueue:
    """
    任务队列：纯逻辑对象，不继承 BaseTask。
    由外部调用 tick() 推进。

    =========================================================
    状态流转
    =========================================================
    SCHEDULED  --(trigger_time ≤ now + 有名额)--> PENDING
    PENDING    --(被 pick)--> RUNNING
    RUNNING    --(SUCCESS)--> IN_PROGRESS --(时间到)--> DONE
               --(RETRY)--> PENDING
               --(FAILED)--> FAILED

    =========================================================
    核心概念
    =========================================================
    trigger_time：最早可执行时间（硬约束）
        - now < trigger_time  → 绝对不执行，留在 SCHEDULED
        - now ≥ trigger_time  → 可以执行，等待被 pick

    Max Active：占军队队列型任务同时 IN_PROGRESS 的上限
        - 只对 requires_march_queue=True 的工厂生效
        - 非占用型任务不检查

    FIFO：到点的多个任务按插入顺序排队
        - 插入顺序天然等于触发时间顺序
        - 初始填充同时插入的 trigger 都是 0
        - 后续 follower 按上一个任务的 finish 顺序插入

    =========================================================
    建立时机
    =========================================================
    初始填充：每个工厂启动时按"初始数量"建第一批
    后续补建：占军队队列型每进一个 IN_PROGRESS 立即补建
              （非占用型也补建，靠 count 上限控制）
    =========================================================
    """

    def __init__(self, executor, app, scene):
        self.executor = executor
        self.app = app
        self.scene = scene

        self.tasks = []
        self.factories = []
        self.current_interaction = None

        self.started = False
        self.paused = False

        # ====================================================
        # 任务重排参数
        # ====================================================
        # 单个任务因 TaskRestartRequested 被重排的次数上限。
        # 超过后不再重排，直接标记 FAILED 推进到下一个任务，
        # 避免环境问题让同一个任务无限循环。
        # 目前是队列级默认值，后续可下沉到 TaskFactory
        # 做成 per-factory 配置。
        self.max_restart_count = 2

        # 重排后到下次执行的等待秒数。
        # 退出游戏弹窗刚被 ESC 关掉，界面可能还没稳定；
        # 短暂等待避免下一轮立刻在旧帧上误判。
        self.restart_delay = 1.0

        # --------------------------------------------------------
        # ====================================================
        # 失败策略（队列级全局参数）
        # ====================================================
        # True（默认）：某工厂的全部任务都进入终态（DONE/FAILED）但
        #   提交数还没用完 count 时，继续补建下一个任务——失败的次数
        #   也算在 count 里，跑满为止。
        # False：出现上述"卡死"局面时把工厂标记 exhausted，剩余次数
        #   作废，该类型停止。
        # 该值由 QueueTaskBase.run() 在构造队列时从 GUI 配置注入。
        self.continue_after_failure = True
        # --------------------------------------------------------
        # 最大失败次数（队列级全局参数，0/未配置 = 不限）。
        # 某类型任务的失败次数达到上限后：不再补建该类型，
        # 已建实例继续执行，剩余 count 作废（factory.exhausted）。
        # 任务级 max_failures > 0 时优先于本值（_effective_max_failures）。
        # 注入：QueueTaskBase.run() 与 continue_after_failure 同源。
        # --------------------------------------------------------
        self.max_failures = 0

        # --------------------------------------------------------
        # 执行耗时统计（5.4）：按 type_id 聚合的单次交互耗时样本。
        # 计时点 = _do_interaction 里 RUNNING → 返回，
        # 即一次真实交互（RETRY 等待间隔不计入）。
        # 样本按工厂聚合，窗口 _SAMPLE_WINDOW 防无限 count 场景增长。
        # 持久化由 QueueTaskBase 子类在 run() 收尾做（本类纯逻辑零 IO）。
        # --------------------------------------------------------
        # 执行前钩子（5.7 任务间流转）：pick 出任务后、置 RUNNING 前
        # 调用 task。返回 falsy → 本次不执行，任务延后重试。
        # 典型用途：按任务 user_id 切换应用分身。默认 None = 无钩子，
        # 调度行为与老版本完全一致。
        # --------------------------------------------------------
        self.before_interaction = None
        # 钩子拒绝执行后的重试延迟（秒）：分身启动失败等现场不可用
        # 情况下，延后重试避免空转。仅 before_interaction 非 None 时生效。
        # 5.9：钩子拒绝时可设 hook_retry_delay 覆盖本默认值（如跨天
        # 历史跳过延到次日 00:00），消费后重置为默认。
        self.before_interaction_retry_delay = 5.0
        self._hook_retry_delay = None
        # --------------------------------------------------------
        # 跨天恢复回调（5.9）：tick 检测本地日期翻转时，对 exhausted
        # 工厂逐个询问（回调 True = 解除 exhausted）。None=不启用。
        # _rollover_day 记 (tm_yday, tm_year)，None=首次 tick 必查。
        # --------------------------------------------------------
        self.rollover_callback = None
        self._rollover_day = None
        self.execution_samples = {}   # {type_id: deque[float]}

        # --------------------------------------------------------
        # 事件驱动调度：
        # - wake_callback：队列状态变化时通知主循环"现在有活干了"，
        #   取代固定间隔轮询。回调可能从任意线程触发，实现方自行保证
        #   线程安全；回调异常吞掉记 debug，绝不拖垮调度。
        # - version：对外可见状态变化的单调递增计数，UI 刷新用它
        #   门控，避免每 tick 全量 get_snapshot。
        # - _in_progress_count：按 factory_key 维护的 O(1) IN_PROGRESS
        #   计数，消除 _activate_scheduled / _pick_next 里每任务全量
        #   扫描的 O(N²) 热点。普通 dict + get(key, 0)，不用
        #   defaultdict（避免 getattr 探测时意外建键）。
        # --------------------------------------------------------
        self.wake_callback = None
        # --------------------------------------------------------
        # 任务历史记录回调（5.8）：真实终态点（DONE / FAILED）触发，
        # 签名 (task, success: bool, error: str|None)。TaskQueue 保持
        # 纯逻辑零 IO，持久化由 UnifiedQueue 挂回调做（与 wake_callback
        # 同模式）。回调异常吞掉记 debug，绝不拖垮调度；None=无回调，
        # 调度行为与老版本完全一致。
        # --------------------------------------------------------
        self.history_callback = None
        self.version = 0
        self._in_progress_count = {}

    def _fire_history(self, task, success, error=None):
        """终态历史回调统一出口：异常吞掉记 debug，不拖垮调度。"""
        cb = self.history_callback
        if cb is None:
            return
        try:
            cb(task, success, error)
        except Exception as e:
            logger.debug(f"TaskQueue history_callback error: {e}")

    _SAMPLE_WINDOW = 20

    # --------------------------------------------------------
    # 事件驱动基础设施（B1.1 / B1.3）
    # --------------------------------------------------------

    def _notify_wake(self):
        """
        通知主循环"队列有变化，可以提前 tick"。
        回调崩溃只记 debug：唤醒失败最坏退化为等下一个兜底间隔，
        绝不能让 callback 的异常打断状态流转本身。
        """
        cb = self.wake_callback
        if cb is None:
            return
        try:
            cb()
        except Exception as e:
            logger.debug(f"TaskQueue wake_callback error: {e}")

    def _bump(self):
        """
        状态可见变化统一出口：version+1（UI 门控用）+ 唤醒通知。
        所有让"队列对外观感"变化的位置都必须走这里，
        状态无变化的内部扫描不得调用（version 不动 = UI 可跳过刷新）。
        """
        self.version += 1
        self._notify_wake()

    def _sync_in_progress(self, task, old_status, new_status):
        """
        维护 per-factory 的 O(1) IN_PROGRESS 计数。
        key 取 getattr(task, 'factory_key', None)：无 key 的任务
        （不走工厂的裸 add）不进计数器，_count_in_progress 对它们
        返回 0，语义与旧的全量扫描一致。
        """
        key = getattr(task, "factory_key", None)
        if key is None:
            return
        if old_status == TaskStatus.IN_PROGRESS and new_status != TaskStatus.IN_PROGRESS:
            self._in_progress_count[key] = max(
                0, self._in_progress_count.get(key, 0) - 1
            )
        elif new_status == TaskStatus.IN_PROGRESS and old_status != TaskStatus.IN_PROGRESS:
            self._in_progress_count[key] = (
                self._in_progress_count.get(key, 0) + 1
            )

    def _set_status(self, task, new_status):
        """
        任务状态赋值统一入口：赋值 + 计数同步 + _bump。
        队列内所有 task.status 写入必须走这里，保证 IN_PROGRESS
        计数器与真实状态永远一致，也保证每次流转都触发唤醒。
        """
        old = getattr(task, "status", None)
        task.status = new_status
        self._sync_in_progress(task, old, new_status)
        self._bump()

    def _drop_in_progress_ref(self, task):
        """
        任务被移出队列（remove_task / clear）时归还 IN_PROGRESS 名额。
        只处理计数器；状态本身不再改写（任务对象已离开队列）。
        """
        if getattr(task, "status", None) == TaskStatus.IN_PROGRESS:
            self._sync_in_progress(task, TaskStatus.IN_PROGRESS, TaskStatus.DONE)

    def start(self):
        self.started = True
        self.paused = False
        # start 本身不改状态机，但主循环需要立刻感知"可以跑了"。
        self._bump()
        logger.info("TaskQueue started")

    def stop(self):
        self.started = False
        self._bump()
        logger.info("TaskQueue stopped")

    def pause(self):
        self.paused = True
        self._bump()
        logger.info("TaskQueue paused")

    def resume(self):
        self.paused = False
        # resume 后主循环必须立刻醒来继续 tick，不能等兜底间隔。
        self._bump()
        logger.info("TaskQueue resumed")

    def _record_execution(self, task, seconds):
        """
        记录一次交互耗时样本。
        type_id 缺失（未走 JSON 工厂的老任务）不统计。
        """
        tid = getattr(task, "type_id", None)
        if not tid:
            return
        samples = self.execution_samples.setdefault(
            tid, deque(maxlen=self._SAMPLE_WINDOW)
        )
        samples.append(float(seconds))

    def _on_task_failed(self, task):
        """
        失败终态统一汇聚点（最大失败次数功能）。

        三个 FAILED 入口（FAILED 结果 / run_interaction 异常 /
        restart 超限）都调这里。one_shot / cron 工厂跳过——
        失败也消耗次数（finished_count），叠加失败计数会双重点火；
        exhausted 工厂也不再累计（补建已被挡，计数无意义）。

        queue.max_failures 作为兜底上限传给工厂判定。
        """
        factory = self._find_factory(task)
        if factory is None or factory.one_shot or factory.cron:
            return
        if factory.exhausted:
            return
        factory._check_failures(self.max_failures)


    def add(self, task):
        """
        加入队列。根据 trigger_time 决定初始状态：
          - trigger_time ≤ now → PENDING（立即可以执行）
          - trigger_time > now → SCHEDULED（等触发时间）
        """
        if getattr(task, "task_id", None) is None:
            task.task_id = uuid.uuid4().hex[:8]

        if not hasattr(task, "trigger_time"):
            task.trigger_time = 0.0
        if not hasattr(task, "next_trigger_delay"):
            task.next_trigger_delay = 0.0

        now = time.time()
        if getattr(task, "status", None) == TaskStatus.FAILED:
            # 调用方（cron 预置失败等）已判定终态，不要覆盖为 PENDING，
            # 否则 all_done() 因非终态任务永远不收敛。
            pass
        elif task.trigger_time <= now:
            task.status = TaskStatus.PENDING
        else:
            task.status = TaskStatus.SCHEDULED

        task.estimated_finish_time = None
        task.finished_at = None
        task.next_retry_time = 0.0
        task.last_error = None
        if not hasattr(task, "paused"):
            task.paused = False

        # 重排计数器：从 0 起算，只在 _handle_restart_requested 里 +1。
        # 每次进入队列都重置，follower 是全新实例自然从 0 开始。
        task.restart_count = 0

        self.tasks.append(task)
        # 新任务无论落什么初始状态都是"队列观感变化"（有新东西要
        # 调度了），即使初始状态不是 PENDING 也要 bump——主循环需要
        # 醒来重算 next_wakeup_time。注意此时任务刚 append，若初始
        # 状态恰为 IN_PROGRESS（罕见，调用方预置），计数按 key 正常 +1。
        self._sync_in_progress(
            task, None, getattr(task, "status", None)
        )
        self._bump()
        logger.info(
            f"TaskQueue add: {task.name} ({task.task_id}) "
            f"status={task.status.value}"
        )
        return task.task_id

    def add_factory(self, factory: TaskFactory):
        self.factories.append(factory)
        # 新工厂意味着 _replenish 即将建任务、stalled 扫描新增对象，
        # 主循环必须醒来。仅当工厂尚未初始填充时才 bump：已填充工厂
        # 重复注册不会带来新任务，避免无谓的空唤醒。
        if not factory.initial_filled:
            self._bump()
        logger.info(
            f"TaskQueue add factory: {factory.name_prefix} "
            f"x {factory.count}, max_active={factory.max_active}, "
            f"march_queue={factory.requires_march_queue}, "
            f"delay={factory.next_trigger_delay}"
        )

    def remove_task(self, task_id):
        for i, t in enumerate(self.tasks):
            if t.task_id == task_id:
                self.tasks.pop(i)
                # 移除对象若占着 IN_PROGRESS 名额必须归还计数器，
                # 否则 max_active 永远被幽灵任务占满。
                self._drop_in_progress_ref(t)
                self._bump()
                logger.info(f"TaskQueue remove: {t.name} ({task_id})")
                if self.current_interaction is t:
                    self.current_interaction = None
                return True
        return False

    def clear(self):
        # 全量清空：先按当前队列把 IN_PROGRESS 计数清零，再清容器。
        for t in self.tasks:
            self._drop_in_progress_ref(t)
        self.tasks.clear()
        self.factories.clear()
        self.current_interaction = None
        self._bump()
        logger.info("TaskQueue cleared")

    def pause_task(self, task_id):
        for t in self.tasks:
            if t.task_id == task_id:
                t.paused = True
                # paused 改变调度观感（next_wakeup_time 会跳过它），
                # 通知主循环与 UI。
                self._bump()
                logger.info(f"TaskQueue pause_task: {t.name}")
                return True
        return False

    def resume_task(self, task_id):
        for t in self.tasks:
            if t.task_id == task_id:
                t.paused = False
                # 恢复的任务可能立即可以 pick，主循环必须醒来。
                self._bump()
                logger.info(f"TaskQueue resume_task: {t.name}")
                return True
        return False

    # --------------------------------------------------------
    # 主 tick
    # --------------------------------------------------------


    def tick(self):
        """
        外部需要调用本方法推进调度（事件驱动下按 next_wakeup_time /
        wake_callback 唤醒，固定间隔仅作兜底）。

        顺序：
          1. 检查 IN_PROGRESS 是否到期
          2. 若已有任务在交互，直接返回，保证同屏互斥
          3. SCHEDULED → PENDING（trigger_time 到 + 有名额）
          4. 挑一个 PENDING 做交互
          5. 初始填充（每个工厂首次启动时执行一次）
          6. 失败策略扫描：全部终态但次数未用完的工厂，按策略补建或停止
        """

        now = time.time()

        # 1. IN_PROGRESS 到期处理
        self._check_in_progress(now)

        # 2. 屏幕互斥：同一时刻只允许一个交互
        if self.current_interaction is not None:
            return

        # 3. SCHEDULED → PENDING
        self._activate_scheduled(now)

        # 4. 挑一个 PENDING 交互
        candidate = self._pick_next(now)
        if candidate is not None:
            self._do_interaction(candidate)

        # 5. 初始填充
        self._replenish()

        # 6. 失败策略：补建 / 停止
        self._check_stalled_factories(now)

        # 7. 跨天恢复（5.9）：历史判断预收敛标 exhausted 的工厂，
        #    日期翻转后由队列问回调能否复活（重判 + 重排 trigger）。
        self._check_day_rollover(now)

    def _check_day_rollover(self, now):
        """
        跨天恢复（5.9）：对 exhausted 且带 rollover 回调的工厂，
        本地日期与上次检查不同时调回调。回调 True = 该工厂已解除
        exhausted（由回调方重置状态并重排触发时间）。

        判定用本地 date 而非 tick 间隔：无任务可跑时 tick 仍按
        next_wakeup_time 稀疏唤醒，午夜后首个 tick 必然覆盖。
        """
        cb = self.rollover_callback
        if cb is None:
            return
        today = time.localtime(now).tm_yday
        year = time.localtime(now).tm_year
        if (today, year) == self._rollover_day:
            return
        self._rollover_day = (today, year)
        for factory in self.factories:
            if not factory.exhausted:
                continue
            try:
                if cb(factory):
                    logger.info(
                        f"TaskQueue rollover: {factory.name_prefix} "
                        f"跨天恢复，重新参与调度"
                    )
            except Exception as e:
                logger.debug(f"TaskQueue rollover error: {e}")

    # --------------------------------------------------------
    # 内部逻辑
    # --------------------------------------------------------

    def _check_in_progress(self, now):
        """
        检查所有 IN_PROGRESS 任务：
          - 还没到 estimated_finish_time：跳过
          - 到时间了：调用 task.check_completed() 二次校验
              - 通过 → DONE
              - 不通过 → PENDING，next_retry_time 延后 5s
        """
        for task in self.tasks:
            if task.paused:
                continue
            if task.status != TaskStatus.IN_PROGRESS:
                continue
            if task.estimated_finish_time is None:
                continue
            if now < task.estimated_finish_time and task.finished_at and task.finished_at > now:
                continue

            try:
                ok = task.check_completed()
            except Exception as e:
                ok = False
                task.last_error = str(e)

            if ok:
                self._set_status(task, TaskStatus.DONE)
                task.finished_at = now
                # 5.8 历史记录：真实成功终态（check_completed 二次确认）
                self._fire_history(task, True)
                # one_shot / cron：终态即触发下一次排程（次数在这里扣减）
                self._reschedule_for_next_run(task, now)
                logger.info(f"TaskQueue done: {task.name}")
            else:
                self._set_status(task, TaskStatus.PENDING)
                task.next_retry_time = now + 5
                logger.info(f"TaskQueue recheck failed: {task.name}")

    # --------------------------------------------------------
    # 内部逻辑
    # --------------------------------------------------------


    def _activate_scheduled(self, now):
        """
        把 trigger_time 已到、且有名额的 SCHEDULED 任务转 PENDING。

        trigger_time 是硬约束：
          - trigger_time > now  → 无论有多少空闲名额都不激活
          - trigger_time ≤ now  → 才开始考虑名额

        名额只对占军队队列型任务检查：
          IN_PROGRESS 数 < factory.max_active 才允许激活。
        非占用型任务不检查名额（max_active 对它无意义）。
        """
        for task in self.tasks:
            if task.paused:
                continue
            if task.status != TaskStatus.SCHEDULED:
                continue
            if task.trigger_time > now:
                continue

            factory = self._find_factory(task)
            if factory is not None and factory.requires_march_queue:
                in_progress = self._count_in_progress(factory.key)
                if in_progress >= factory.max_active:
                    continue

            logger.info(
                f"TaskQueue activate: {task.name} "
                f"(trigger={task.trigger_time:.0f})"
            )
            self._set_status(task, TaskStatus.PENDING)

    def _pick_next(self, now):
        """
        按插入顺序（FIFO）找第一个可执行的 PENDING 任务。

        为什么 FIFO 就够了：
          任务的插入顺序天然与 trigger_time 顺序一致。
          - 初始填充时同时插入的几个任务 trigger 都是 0
          - 后续 follower 按"上一个任务的 finish"顺序插入
            所以先插入的 trigger 一定更早
          因此 FIFO 就是"最早到点的先跑"。

        占军队队列型任务额外检查 IN_PROGRESS < max_active；
        不占队列型任务不检查。
        """
        for task in self.tasks:
            if task.paused:
                continue
            if task.status != TaskStatus.PENDING:
                continue
            if task.next_retry_time > now:
                continue

            factory = self._find_factory(task)
            if factory is not None and factory.requires_march_queue:
                in_progress = self._count_in_progress(factory.key)
                if in_progress >= factory.max_active:
                    continue

            return task
        return None

    def next_wakeup_time(self):
        """
        下一次需要 tick 的最早时间戳；None = 无明确时间点
        （调用方用兜底间隔）。

        与 UnifiedQueue._next_wake_time 语义对齐，差异点（本队列
        单线程交互互斥）：
          - RUNNING：当前交互结束前不该被唤醒打断 → 跳过。
            tick 由交互返回后的 _bump 自然唤醒。
          - IN_PROGRESS：estimated_finish_time 非 None 才是候选；
            None（如等待外部事件）交给兜底间隔。
          - SCHEDULED：trigger_time 是硬约束，候选。
          - PENDING：max(next_retry_time, now)——next_retry_time
            已过 = 立即可跑 → now（等价于"马上"，返回 now 而非 0，
            让调用方 wait = next_ts - time.time() ≈ 0）。
          - paused / DONE / FAILED：不产生唤醒点。
        """
        now = time.time()
        candidates = []
        for task in self.tasks:
            if getattr(task, "paused", False):
                continue
            status = task.status
            if status in (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.RUNNING):
                continue
            if status == TaskStatus.IN_PROGRESS:
                finish = getattr(task, "estimated_finish_time", None)
                if finish is not None:
                    candidates.append(finish)
            elif status == TaskStatus.SCHEDULED:
                candidates.append(task.trigger_time)
            elif status == TaskStatus.PENDING:
                retry = getattr(task, "next_retry_time", 0.0) or 0.0
                candidates.append(retry if retry > now else now)
        if not candidates:
            return None
        return min(candidates)

    def _do_interaction(self, task):
        """
        执行一次交互：
          - 切成 RUNNING
          - 调 task.run_interaction() 拿 (InteractionResult, wait_seconds)
          - 按结果更新状态
          - SUCCESS：常规任务立即建立同类的下一个任务；
            one_shot / cron 任务不建 follower（"一次"要等
            check_completed() 确认，排程在终态路径里做）
          - FAILED：先问 _reschedule_for_next_run（one_shot / cron
            自重排），常规任务交由 tick 的 stalled 扫描按失败策略处理
        异常处理：
        - TaskRestartRequested → 走重排流程（见 _handle_restart_requested）
        - 其它异常            → 记 FAILED，不拖垮整个 tick
        """
        # 5.7 任务间流转：执行前钩子（切应用分身）。返回 falsy =
        # 现场不可用（如分身启动失败），任务延后重试，不算失败。
        hook = self.before_interaction
        if hook is not None:
            try:
                ok = bool(hook(task))
            except Exception as e:
                logger.error(f"TaskQueue before_interaction error: {task.name}", e)
                ok = False
            if not ok:
                self._set_status(task, TaskStatus.PENDING)
                # 5.9：钩子可设 hook_retry_delay 指定本次延后时长
                # （如跨天历史跳过延到次日 00:00），消费后重置。
                delay = self._hook_retry_delay
                self._hook_retry_delay = None
                task.next_retry_time = time.time() + max(
                    0.0, delay if delay is not None
                    else self.before_interaction_retry_delay)
                logger.info(
                    f"TaskQueue before_interaction declined: {task.name} "
                    f"in {task.next_retry_time - time.time():.1f}s"
                )
                return

        self.current_interaction = task
        self._set_status(task, TaskStatus.RUNNING)
        logger.info(f"TaskQueue interaction: {task.name}")

        started_at = time.perf_counter()
        try:
            result, wait_seconds = task.run_interaction()
        except TaskRestartRequested as e:
            # 现场已不可信（例如恢复层 ESC 误触发退出游戏弹窗）。
            # 交给 _handle_restart_requested 决定重排还是失败。
            self._record_execution(
                task, time.perf_counter() - started_at)
            self.current_interaction = None
            self._handle_restart_requested(task, e)
            return
        except Exception as e:
            logger.error(f"TaskQueue exception: {task.name}", e)
            self._record_execution(
                task, time.perf_counter() - started_at)
            self._set_status(task, TaskStatus.FAILED)
            task.last_error = str(e)
            self.current_interaction = None
            self._fire_history(task, False, str(e))
            self._on_task_failed(task)
            # one_shot / cron 也可能在这里终态，统一交给重排判定
            self._reschedule_for_next_run(task, time.time())
            return
        self._record_execution(task, time.perf_counter() - started_at)

        self.current_interaction = None

        if result == InteractionResult.SUCCESS:
            # 统一进 IN_PROGRESS，wait=0 的任务下一 tick 会转 DONE
            self._set_status(task, TaskStatus.IN_PROGRESS)
            factory = self._find_factory(task)
            # 如果是一次性任务，则清空下一次任务触发时间,这两种由_reschedule_for_next_run控制
            # 10-22 这里对本次已经success的任务处理有点问题，
            if factory is not None and (factory.one_shot or factory.cron):
                task.estimated_finish_time = time.time()
            else:
                task.estimated_finish_time = time.time() + max(0.0, wait_seconds)
                task.finished_at = time.time()

            # one_shot / cron 的下一次排程不在这里做：
            # "一次"要等 check_completed() 确认真正完成才算数。
            if not self._is_special_task(task):
                # 立即建立同类的下一个任务
                self._create_follower(task)

            logger.info(
                f"TaskQueue wait: {task.name} in {task.estimated_finish_time:.1f}s"
            )
            return

        if result == InteractionResult.RETRY:
            self._set_status(task, TaskStatus.PENDING)
            task.next_retry_time = time.time() + max(1.0, wait_seconds)
            logger.info(
                f"TaskQueue retry: {task.name} in {wait_seconds:.1f}s"
            )
            return

        # 默认终态失败；one_shot / cron 由 _reschedule_for_next_run 改写去向
        self._set_status(task, TaskStatus.FAILED)
        self._fire_history(task, False, task.last_error)
        self._on_task_failed(task)
        if not self._reschedule_for_next_run(task, time.time()):
            logger.info(
                f"TaskQueue failed: {task.name} {task.last_error}"
            )
            return
        # one_shot / cron 已由 _reschedule_for_next_run 决定去向；
        # 常规任务的失败由 tick 的 stalled 扫描按失败策略补建或停止。

    def _is_special_task(self, task):
        """
        任务是否属于 one_shot / cron 工厂。
        这两类任务的下一次排程由 _reschedule_for_next_run 负责，
        与常规 follower / stalled 路径互斥。
        """
        factory = self._find_factory(task)
        return factory is not None and (
            factory.one_shot or factory.cron
        )

    def _handle_restart_requested(self, task, exc):
        """
        处理 TaskRestartRequested：决定重排还是标记失败。

        =========================================================
        为什么不用通用 except 统一判 FAILED
        =========================================================
        TaskRestartRequested 表达的是"现场不可信，从头再来"，
        与"这次没做成"不同：
        - 前者值得有限次重排，游戏可能只是弹了个错框；
        - 后者应该遵循任务自身的 RETRY / FAILED 策略。
        混在一起会丢掉重排能力，也会让临时环境问题误判为终态失败。

        =========================================================
        重排策略（当前）
        =========================================================
        - task.restart_count 累计（从 0 起算，本方法入口 +1）
        - ≤ max_restart_count → 状态回到 PENDING，
                                next_retry_time = now + restart_delay
        - > max_restart_count → 状态 FAILED，调度推进到下一个任务

        restart_count 在任务实例上累计，不会因中途 RETRY 清零。
        如果需要"成功一次后再重置"，那是 SUCCESS 路径的事，不在这里动。
        """
        task.restart_count = getattr(task, "restart_count", 0) + 1

        if task.restart_count > self.max_restart_count:
            self._set_status(task, TaskStatus.FAILED)
            self._fire_history(task, False, str(exc))
            self._on_task_failed(task)
            # one_shot / cron 在这里终态同样要决定下一次去向
            self._reschedule_for_next_run(task, time.time())
            logger.info(
                f"TaskQueue restart exceeded: {task.name} "
                f"已重排 {self.max_restart_count} 次仍失败，标记 FAILED: {exc}"
            )
            return
        self._set_status(task, TaskStatus.PENDING)
        task.next_retry_time = time.time() + self.restart_delay
        logger.info(
            f"TaskQueue restart: {task.name} "
            f"({task.restart_count}/{self.max_restart_count}) "
            f"in {self.restart_delay:.1f}s: {exc}"
        )
        
    def _create_follower(self, finished_task):
        """
        任务 SUCCESS 后立即建立同类的下一个任务。

        下一个任务的触发时间 = 本任务完成时间 + next_trigger_delay。

        "本任务完成时间"取值优先级：
          1. estimated_finish_time（IN_PROGRESS 时有值）
          2. finished_at（兜底）
          3. now（最后兜底）

        典型效果：
          - 巨兽 (delay=0)：
              巨兽1 finish=12:05 → 巨兽3 trigger=12:05
              巨兽2 finish=12:06 → 巨兽4 trigger=12:06
          - 宝箱 (delay=86400)：
              宝箱1 DONE=12:00 → 宝箱2 trigger=次日 12:00
              24 小时内宝箱2 留在 SCHEDULED 不会被执行
        """
        factory = self._find_factory(finished_task)
        if factory is None:
            return

        if not factory.can_submit_more():
            logger.info(
                f"TaskQueue follower skipped: "
                f"{factory.name_prefix} 已达 count={factory.count}"
            )
            return

        next_task = factory.create(self.executor, self.app, self.scene)

        base_time = (
            finished_task.estimated_finish_time
            or finished_task.finished_at
            or time.time()
        )
        delay = getattr(next_task, "next_trigger_delay", 0.0)
        next_task.trigger_time = base_time + delay

        self.add(next_task)
        logger.info(
            f"TaskQueue follower: {next_task.name}, "
            f"trigger in {next_task.trigger_time - time.time():.1f}s"
        )

    # --------------------------------------------------------
    # 失败策略 / 自重排
    # --------------------------------------------------------

    def _check_stalled_factories(self, now):
        """
        失败策略扫描：某工厂的全部任务都进入终态（DONE/FAILED），
        但提交数还没用完 count → 该工厂"卡死"了。

        背景：补任务只有两条路径——SUCCESS 后的 _create_follower
        和一次性的 _replenish。任务 FAILED 后两条路都不触发，
        剩余次数永远建不出来，且 all_done() 因 can_submit_more()
        恒 True 而永远不满足，run() 主循环死转。

        按 self.continue_after_failure 二选一：
          True  → 补建下一个任务（trigger = now + next_trigger_delay），
                  失败的次数也算在 count 里，跑满为止。
          False → 标记 factory.exhausted = True，剩余次数作废，
                  该类型停止；can_submit_more() 由此返回 False，
                  all_done() 得以收敛。

        判定细节：
          - 只看本工厂名下的任务（factory_key 匹配）。
          - 有 PENDING / RUNNING / IN_PROGRESS / SCHEDULED 在身
            就不算卡死——SCHEDULED 覆盖 cron 下一次触发与
            next_trigger_delay 延迟两种情形。
          - exhausted / can_submit_more 已 False 的工厂直接跳过。
          - one_shot / cron 工厂不走这里：它们的重排在
            _reschedule_for_next_run 里做，且终态即"次数已减"，
            不存在卡死形态。

        多 user 语义（user_id 过滤 bug 修复）：
          本方法不再按 tick 传参的 user_id 过滤工厂。多 user 轮转时
          tick 可能一轮没 pick 到任何任务（user_id=None），旧实现
          会把 user_id=0 的工厂全部跳过，卡死永远无法解除。
          补建归属依赖 factory.user_id——TaskFactory.create() 在
          建任务时已把工厂的 user_id 盖章到实例上，与 tick 参数无关。

        复杂度：开头一次性建 by_factory 索引（O(N)），循环内每个
        工厂按 key 取自有任务（O(own)），整体 O(N+F)，
        替代旧实现"每工厂全量扫任务"的 O(F×N)。
        """
        by_factory = {}
        for t in self.tasks:
            by_factory.setdefault(
                getattr(t, "factory_key", None), []
            ).append(t)

        for factory in self.factories:
            if factory.exhausted or not factory.can_submit_more():
                continue
            if factory.one_shot or factory.cron:
                continue

            own = by_factory.get(factory.key, [])
            # 还没有任何任务（例如全部被手动移除）不算卡死，
            # 交给初始填充 / follower 的正常路径处理。
            if not own:
                continue
            if any(
                t.status not in (TaskStatus.DONE, TaskStatus.FAILED)
                for t in own
            ):
                continue

            # 失败上限（最大失败次数）已在失败终态点把工厂标
            # exhausted，本方法入口守卫会跳过，不会走到这里补建。
            if self.continue_after_failure:
                next_task = factory.create(
                    self.executor, self.app, self.scene
                )
                next_task.trigger_time = now + factory.next_trigger_delay
                self.add(next_task)
                logger.info(
                    f"TaskQueue continue after failure: {next_task.name}, "
                    f"trigger in {factory.next_trigger_delay:.1f}s"
                )
            else:
                factory.exhausted = True
                logger.info(
                    f"TaskQueue factory exhausted: {factory.name_prefix} "
                    f"存在失败任务且失败后停止，剩余次数作废 "
                    f"(submitted={factory.submitted}/{factory.count})"
                )

    def _reschedule_for_next_run(self, task, finished_at):
        """
        one_shot / cron 工厂的任务终态后的下一次排程。

        返回 True 表示该任务由本方法处理（调用方不要再走
        _create_follower / stalled 扫描）；False 表示与一次性 /
        定时无关，走常规路径。

        - one_shot：剩余次数记在 task.one_shot_remaining 上，
          每次终态 -1；仍 >0 时重置为 PENDING（next_retry_time 按
          next_trigger_delay 延后），同一实例循环执行。
          次数收敛由 can_submit_more()（finished_count < count）兜住。
          表达式非法时按 exhausted 处理并告警，绝不吞成无限循环。
        """
        factory = self._find_factory(task)
        if factory is None:
            return False

        if factory.one_shot:
            remaining = getattr(task, "one_shot_remaining", 1) - 1
            task.one_shot_remaining = remaining
            # one_shot 复用单实例、不再 create，把已执行的次数记到
            # finished_count 上（submitted 保持"已 create 数"原语义），
            # can_submit_more() 用 finished_count < count 判断收敛。
            factory.finished_count += 1
            if remaining > 0:
                self._set_status(task, TaskStatus.PENDING)
                task.next_retry_time = finished_at + max(
                    0.0, getattr(task, "next_trigger_delay", 0.0)
                )
                logger.info(
                    f"TaskQueue one shot: {task.name} "
                    f"剩 {remaining} 次"
                )
            else:
                logger.info(
                    f"TaskQueue one shot: {task.name} 次数用完"
                )
            return True

        if factory.cron:
            # cron 复用单实例，每执行一次消耗一个名额；
            # 先解析表达式再扣名额，保证非法表达式一定留下 exhausted 标记。
            # 时区处理见 _next_cron_time：float 会被 croniter 按 UTC 解析。
            try:
                next_time = self._next_cron_time(
                    factory.cron, finished_at
                )
            except (KeyError, ValueError) as e:
                factory.exhausted = True
                logger.error(
                    f"TaskQueue cron invalid: {factory.name_prefix} "
                    f"expr={factory.cron!r}: {e}"
                )
                return True
            factory.finished_count += 1
            if not factory.can_submit_more():
                logger.info(
                    f"TaskQueue cron: {factory.name_prefix} "
                    f"次数用完 ({factory.count})，不再排下一次"
                )
                return True
            self._set_status(task, TaskStatus.SCHEDULED)
            task.trigger_time = next_time
            logger.info(
                f"TaskQueue cron: {task.name} 下次触发 "
                f"{self._fmt_clock(next_time, time.time())}"
            )
            return True

        return False

    def _next_cron_time(self, expr, base_ts):
        """
        cron 表达式在 base_ts 之后的下一次触发点（本地纪元秒）。

        croniter 传 float 时间戳会按 UTC 解析（差时区），必须用
        本地 datetime 进出，再转回本地纪元秒。
        表达式非法抛 ValueError / KeyError，由调用方决定降级方式。
        """
        itr = croniter(expr, datetime.datetime.fromtimestamp(base_ts))
        return itr.get_next(datetime.datetime).timestamp()

    def _replenish(self):
        """
        初始填充：每个工厂启动时按"初始数量"一次性建满。
        只执行一次，用 factory.initial_filled 标记。

        为什么一次性建满，而不是每 tick 建一个：
        - 用户预期"并行=2 时队列里立刻出现巨兽1、巨兽2"
        - 每 tick 建一个会延迟一个 tick_interval，看起来只建了 1 个
        - 更关键的是：_create_follower 也会消耗 factory.submitted 名额，
            如果用 submitted 判断初始填充是否完成，会被 follower 抢跑，
            导致本该初始建的巨兽2 永远建不出来。
        用独立标记 initial_filled 就完全避开这个问题。

        初始数量：
        - 一次性任务   ：1（整个工厂共用一个实例循环执行）
        - 占军队队列型：min(max_active, count)，count=0 时取 max_active
        - 非占用型   ：1
        """
        for factory in self.factories:
            if factory.initial_filled:
                continue

            target = self._initial_count(factory)
            built = 0
            for _ in range(target):
                if factory.exhausted:
                    break
                if factory.count > 0 and factory.submitted >= factory.count:
                    break
                task = factory.create(self.executor, self.app, self.scene)
                if factory.one_shot:
                    # 一次性任务的剩余次数记在实例上，
                    # 终态时由 _reschedule_for_next_run 扣减。
                    # count=0（无限）对一次性任务无意义，按 1 次处理，
                    # 与 can_submit_more() 的 max(1, count) 口径一致。
                    task.one_shot_remaining = max(1, factory.count)
                if factory.cron:
                    # 首次执行也等 cron 到点：建任务即按 cron 预置
                    # trigger_time（SCHEDULED），而不是立即执行。
                    # 表达式非法则标 exhausted，任务不会被激活。
                    try:
                        task.trigger_time = self._next_cron_time(
                            factory.cron, time.time()
                        )
                    except (KeyError, ValueError) as e:
                        factory.exhausted = True
                        # 任务永远不会被激活，标 FAILED 让 all_done() 收敛
                        # 走 _set_status 保证状态写入口径统一（此时尚未
                        # 入列，计数器无影响，多出的 bump 无害）。
                        self._set_status(task, TaskStatus.FAILED)
                        task.last_error = f"invalid cron expr: {factory.cron!r}"
                        logger.error(
                            f"TaskQueue cron invalid: "
                            f"{factory.name_prefix} "
                            f"expr={factory.cron!r}: {e}"
                        )
                self.add(task)
                built += 1

            factory.initial_filled = True
            logger.info(
                f"TaskQueue initial fill: {factory.name_prefix} "
                f"built {built}/{target}"
            )

    def _initial_count(self, factory):
        # 一次性任务整个工厂只建 1 个实例
        if factory.one_shot:
            return 1
        if factory.requires_march_queue:
            if factory.count == 0:
                return factory.max_active
            return min(factory.max_active, factory.count)
        return 1

    # --------------------------------------------------------
    # 计数辅助
    # --------------------------------------------------------

    def _find_factory(self, task):
        key = getattr(task, "factory_key", None)
        if key is None:
            return None
        for f in self.factories:
            if f.key == key:
                return f
        return None

    def _count_in_progress(self, factory_key):
        """
        某工厂当前 IN_PROGRESS 的任务数。
        IN_PROGRESS = 军队已派出，占用一个军队队列。

        O(1) 字典读取：计数由 _set_status / _sync_in_progress 在每次
        状态流转时增量维护，替代旧实现的全量任务扫描
        （_activate_scheduled + _pick_next 每 tick 各扫一遍 → O(N²)）。
        无 key（未走工厂的裸任务）返回 0，与旧语义一致。
        """
        return self._in_progress_count.get(factory_key, 0)

    # --------------------------------------------------------
    # 快照 / 终止
    # --------------------------------------------------------

    def get_snapshot(self):
        """
        返回队列当前状态快照，用于 UI / 日志展示。

        计数字段：
          - total            任务总数
          - scheduled        等待触发时间
          - pending          等待交互
          - running          正在交互
          - in_progress      等待游戏内完成
          - done             已完成
          - failed           失败
          - current          当前正在交互的任务名

        任务明细列表（空列表不放进快照，避免 UI 空行）：
          - scheduled_tasks   等待触发的任务，按 trigger_time 升序 = 触发顺序，
                              每项 "任务名 预计执行时刻"
          - pending_tasks     等待交互的任务名，按执行顺序（FIFO）
          - in_progress_tasks 已交互完成、等待游戏内确认的任务，
                              每项 "任务名 预计完成时刻"
          - failed_tasks      失败任务名

        DONE 不出明细列表：任务对象不会被移除，无限 count 下列表会无限增长。
        """
        now = time.time()
        scheduled = pending = running = in_progress = 0
        done = failed = 0

        scheduled_items = []
        pending_tasks = []
        in_progress_items = []
        failed_tasks = []

        for t in self.tasks:
            name = t.name
            user_id=t.user_id
            name = str(user_id) + "-"+ name
            if t.status == TaskStatus.SCHEDULED:
                scheduled += 1
                scheduled_items.append(
                    (t.trigger_time,
                     f"{name} {self._fmt_clock(t.trigger_time, now)}")
                )
            elif t.status == TaskStatus.PENDING:
                pending += 1
                pending_tasks.append(name)
            elif t.status == TaskStatus.RUNNING:
                running += 1
            elif t.status == TaskStatus.IN_PROGRESS:
                in_progress += 1
                if t.estimated_finish_time is not None:
                    in_progress_items.append(
                        (t.estimated_finish_time,
                         f"{name} {self._fmt_clock(t.estimated_finish_time, now)}")
                    )
                else:
                    in_progress_items.append((now, name))
            elif t.status == TaskStatus.DONE:
                done += 1
            elif t.status == TaskStatus.FAILED:
                failed += 1
                failed_tasks.append(name)

        # 插入序跨工厂时可能偏离触发序，这里显式按 trigger_time 排。
        scheduled_items.sort(key=lambda item: item[0])

        snapshot = {
            "total": len(self.tasks),
            "scheduled": scheduled,
            "pending": pending,
            "running": running,
            "in_progress": in_progress,
            "done": done,
            "failed": failed,
            "current": (
                self.current_interaction.name
                if self.current_interaction else "-"
            ),
        }
        if scheduled_items:
            snapshot["scheduled_tasks"] = [s for _, s in scheduled_items]
        if pending_tasks:
            snapshot["pending_tasks"] = pending_tasks
        if in_progress_items:
            snapshot["in_progress_tasks"] = [s for _, s in in_progress_items]
        if failed_tasks:
            snapshot["failed_tasks"] = failed_tasks
        return snapshot

    @staticmethod
    def _fmt_clock(ts, now):
        """
        时间戳 → 界面可读的预计时刻：
          - 今天   → "14:32"
          - 非今天 → "09-01 14:32"
        """
        lt = time.localtime(ts)
        if time.localtime(now).tm_yday == lt.tm_yday:
            return time.strftime("%H:%M:%S", lt)
        return time.strftime("%m-%d %H:%M:%S", lt)

    def all_done(self):
        """
        队列是否全部结束：
          - 没有任何任务且没有任何工厂 → 视为未运行，返回 False
          - 有任何任务未到 DONE / FAILED → False
          - 有任何工厂还能继续提交 → False
          - 否则 True

        失败策略下的收敛：
          - continue_after_failure=True 时，卡死工厂会在 tick 的
            stalled 扫描里补建下一个任务，can_submit_more 随 count
            用尽而变 False，这里自然收敛。
          - =False 时卡死工厂被标 exhausted，can_submit_more 直接
            返回 False。修复了旧实现中"存在失败任务时本方法永远
            不满足、run() 主循环死转"的问题。
          - one_shot / cron 工厂：submitted 只记已 create 的实例数
            （通常为 1），执行次数收敛看 finished_count——每终态 +1，
            finished_count >= count 时 can_submit_more=False。
        """
        if not self.tasks and not self.factories:
            return False

        for t in self.tasks:
            if t.status not in (TaskStatus.DONE, TaskStatus.FAILED):
                return False

        for f in self.factories:
            if f.can_submit_more():
                return False

        return True