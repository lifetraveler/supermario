---
name: automation-framework-arch
version: 1.0
description: |
  自动化框架的架构设计与开发。用于：
  - 修改队列调度 / 参数传递 / 注册机制前读取历史设计意图
  - 新增任务时理解框架提供的契约
  - 防止 AI 在架构未变更的情况下臆造新机制
  本 Skill 不指导具体业务步骤编写，业务开发看 Skill B。
trigger_keywords:
  - 架构任务
  - 架构
  - 分层
  - TaskQueue
  - 状态机
  - extra_config
  - 配置注入
  - 注册机制
  - 恢复机制
  - 调度
---

# Skill A：自动化框架架构基础（稳定层）

```
┌─────────────────────────────────────────┐
│ Caller / GUI / 配置                       │
└────────────────────┬────────────────────┘
                     ▼
┌─────────────────────────────────────────┐
│ TaskQueue / TaskFactory                   │
│ 循环、次数、并发、trigger_time            │
└────────────────────┬────────────────────┘
                     ▼
┌─────────────────────────────────────────┐
│ UnifiedQueue（QueueTaskBase 子类）        │
│ 消费 task_config.json → TaskFactory       │
└────────────────────┬────────────────────┘
                     ▼
┌─────────────────────────────────────────┐
│ XxxTask（SGBaseTask 子类）                │
│ 业务编排：组合领域对象、_step、run_interaction │
└────────────────────┬────────────────────┘
                     ▼
┌─────────────────────────────────────────┐
│ 领域对象                                  │
│ Rally / Searcher / Popup / Recovery / ... │
└────────────────────┬────────────────────┘
                     ▼
┌─────────────────────────────────────────┐
│ Element / SceneElement / SceneType       │
└─────────────────────────────────────────┘
```

**设计意图**：

| 层 | 只做 | 绝不涉及 |
|---|---|---|
| 队列层 | 状态流转、次数、并发、trigger 时间 | 任何业务名词 |
| 任务层 | 编排步骤、组合领域对象、_step 重试 | 具体识别 / 点击 / 循环 |
| 领域层 | 识别、点击、解析、状态维护 | 认识其他领域对象 |
| 元素层 | UI 特征、场景定义 | 任何流程逻辑 |

---

## 二、队列调度模型

### 2.1 状态机

```
SCHEDULED --(trigger_time ≤ now + 有名额)--> PENDING
PENDING   --(被 pick，屏幕空闲)--> RUNNING
RUNNING   --(SUCCESS)--> IN_PROGRESS --(时间到)--> DONE
          --(RETRY)--> PENDING
          --(FAILED)--> FAILED
IN_PROGRESS 到点后 check_completed()，不通过 → PENDING（延后 5s）
```

### 2.2 关键设计

- **trigger_time 是硬约束**，不是排序因素。未到绝不执行。
- **FIFO**：已到时间的任务按插入顺序执行，插入顺序天然等于触发顺序。
- **两类任务**：
  - `requires_march_queue=True`（巨兽 / 采集）：初始建 `min(max_active, count)`，pick 时查 `IN_PROGRESS < max_active`。
  - `requires_march_queue=False`（宝箱 / 宠物）：初始建 1 个，不查上限。
- **初始填充用 `factory.initial_filled`**，绝不用 `submitted`（会被 `_create_follower` 递增）。
- **后续补建**：SUCCESS 后立即建下一个，`trigger_time = 完成时间 + next_trigger_delay`。

### 2.3 InteractionResult 语义

| 值 | 含义 | 队列行为 |
|---|---|---|
| `SUCCESS` | 交互完成 | 按 `wait_seconds` 进入 IN_PROGRESS |
| `RETRY` | 暂不可执行（队列繁忙等） | 按 `wait_seconds` 后回到 PENDING |
| `FAILED` | 真失败（体力不足、无法恢复） | 不再重试 |

---

## 三、Task 编排契约

Task 只做三件事：

1. 在 `__init__` 组合领域对象。
2. 在 `run_interaction` 按顺序调用步骤。
3. 用 `_step(func, name)` 处理失败恢复。

**契约**：

- `run_interaction() -> (InteractionResult, wait_seconds)`
- `check_completed() -> bool`，默认 True
- 保留 `_run_once()` 兼容旧队列
- 保留 `run()` 独立运行入口
- 业务步骤必须全部用 `_step` 包裹，不允许裸调用

---

## 四、个性化参数传递

### 4.1 定义与实例

| 名称 | 位置 | 作用 |
|---|---|---|
| `task_types[].params[]` | task_config.json 定义段 | 用户可见配置项声明（name/attr/default/widget/desc） |
| `machines[].apps[].users[].tasks[]` | task_config.json 实例段 | 每设备/应用/分身实际执行的覆盖值 |
| `task.extra_config` | 运行时 | 个性化参数容器，`types.SimpleNamespace()` |

### 4.2 数据流

```
configs/task_config.json
  task_types[].params[]: {"name": "Monster Level", "attr": "monster_level",
                          "default": 1, "widget": {...}, "desc": "..."}
  machines[].apps[].users[].tasks[]: {"type": "...", "enabled": true,
                                      "params": {"monster_level": 1}, ...}
  → 加载器覆盖链：tasks 条目字段 → task_types[].defaults → params[].default
  → UnifiedQueue._build_factories() 生成 TaskFactory(kwargs=params)
  → factory.create: setattr(task, k, v) + setattr(task.extra_config, k, v)
  → 领域方法 getattr(extra_config, 'name', self.xxx_default)
```

### 4.3 五条硬性规则

1. `extra_config` 必须初始化为 `types.SimpleNamespace()`，禁止 `{}` / `None`。
2. 读取一律 `getattr(obj, name, default)`，禁止 `obj.name`。
3. `setattr(task, k, v)` 必须 try-except `AttributeError`（防 `__slots__`）。
4. `setattr(task.extra_config, k, v)` 不加 try-except（失败即架构错误）。
5. 领域任务禁止反向 import 聚合任务类（防循环依赖）。

### 4.4 关键约束

- `params[].name` 是显示名，`attr` 才是实际注入的属性名。**缺 `attr` 会注入到错误属性上**。
- params 的 key 必须与 Task `__init__` 注入字段一一对应，默认值应与 Task 内默认值一致。
- widget 显式声明渲染方式：`switch / number / text / drop_down{options} / multi_drop_down{options}`。
- 实例条目只写用户改过的值，缺省字段运行时回退定义段。

---

## 六、恢复机制

### 6.1 两个级别

| 级别 | 方法 | 动作 | 触发点 |
|---|---|---|---|
| 轻恢复 | `light_recover()` | 关已知弹窗 + ESC（带冷却） | `_wait_element` 等待期间 |
| 重恢复 | `full_recover()` | 关弹窗 → ESC → OCR → 点空白 | `_step` 步骤失败后 |

### 6.2 松耦合设计

- Task 没注入 `self.recovery`，等待行为与原来一致。
- Task 注入了，`_wait_element` 自动轻恢复（通过 `getattr(self, "recovery", None)`）。
- 恢复过程若界面不可信，抛 `TaskRestartRequested` 给队列决定重跑或跳过。

---

## 七、注册机制（JSON 配置驱动）

### 7.1 设计意图

- `TaskQueue` 不认识任何业务名词。
- 业务定义全部在 `configs/task_config.json`（webui 直接读写控制参数）。
- 代码侧只保留 `task_type_map.TASK_TYPE_MAP`（type 短 id → 任务类）；
  JSON 里禁止写 import 路径 / 类名。

### 7.2 配置结构（单文件双段）

```
configs/task_config.json
├─ version: 1
├─ task_types[]   定义段（等价于旧 registrations/reg_*.py）
│    {type, id, name_prefix, description, estimated_seconds,
│     defaults{count,max_active,requires_march_queue,
│               next_trigger_delay,one_shot,cron},
│     params[{name,attr,default,widget,desc}]}
└─ machines[]    实例段（多设备/多应用/多分身 schema）
     {name, enabled, adb_serial,      ← adb -s 预留，未消费
      apps[{package, enabled,
            users[{user_id, enabled,  ← adb --user 预留，未消费
                   queue{tick_interval,continue_after_failure},
                   tasks[{id,enabled,params,...覆盖字段}]}]}]}
```

### 7.3 新增一种任务的三个动作

1. 写任务类（SGBaseTask 子类）。
2. `task_config.json` 的 `task_types[]` 加定义段。
3. `task_type_map.TASK_TYPE_MAP` 加一行映射。

是否启用、跑几次由 `machines` 段的 `tasks[]` 条目决定。

### 7.4 加载与校验

- 加载器 `src/sg/tasks/config_loader/`：结构校验在启动即抛
  `TaskConfigError`（缺文件 / type 重复 / 引用未定义类型 / widget 非法）。
- 本期只消费第一条 enabled 的 machine→app→user 链；
  多设备 `adb -s` / 分身 `--user` 派发是后续功能，schema 已预留。

---

## 八、架构变更记录（追加式）

> 未来若修改以上任何一条设计，必须在此追加：

| 日期 | 变更 | 兼容性 |
|---|---|---|
| — | 初版：SimpleNamespace + getattr + factory 注入 | — |
| — | `_wait_element` / `_wait_and_click` 支持单/多元素，共享 timeout 并行轮询 | 单元素调用完全兼容 |
| 2026-09-30 | 失败补建策略：TaskQueue 新增 `_check_stalled_factories`（tick 末尾扫描"全部终态但 count 未用完"的卡死工厂）+ 队列级 `continue_after_failure`（默认 True=补建跑满次数；False=标 `factory.exhausted` 停止）。修复旧实现中任务 FAILED 后既无 follower 又无 replenish 导致剩余次数丢失、`all_done()` 永不满足、run() 死循环的问题。`TaskFactory.can_submit_more()` 尊重 exhausted | 默认行为=继续跑满，向后兼容；旧"失败即卡死"场景变为按策略收敛 |
| 2026-09-30 | 一次性任务：`TaskFactory.one_shot`，整个工厂只建 1 个实例，`one_shot_remaining` 记剩余次数，终态（SUCCESS/FAILED）后由 `_reschedule_for_next_run` 扣减并重排 PENDING，到 0 终态；不走 `_create_follower`。注册参数 `default_one_shot`，GUI 配置 "{key}: One Shot" | 新增开关默认 False，不启用时调度行为与原来完全一致 |
| 2026-09-30 | 定时任务：`TaskFactory.cron`（croniter 表达式），trigger_time 由 cron 计算，终态后排下一次触发（SCHEDULED），执行 Count 次后停止；非法表达式标 exhausted 防死循环。注册参数 `default_cron`，GUI 配置 "{key}: Cron"。与 next_trigger_delay / one_shot 互斥 | 新增配置默认空=关闭；常规任务行为不变 |
| 2026-09-30 | 配额记账拆分：`submitted` 恢复"已 create 的任务实例数"原语义（所有工厂一致）；单实例复用型（one_shot/cron）的执行次数收敛改由新字段 `finished_count` 承担（每终态 +1，`finished_count >= count` 即收敛）。修正初版实现把 submitted 当"剩余次数"扣减导致 `can_submit_more()` 初始即 False、run() 主循环一次都不进、任务建不出来的问题 | submitted 语义与旧版完全一致；finished_count 为新增字段，常规任务恒为 0 不参与判断 |
| 2026-09-30 | cron 首次执行也等触发点：`_replenish` 建任务时按 cron 预置 `trigger_time`（SCHEDULED），不再"启动即跑一次"；表达式非法在建任务时就标 exhausted + 任务 FAILED。抽取 `_next_cron_time()` 公共方法统一时区处理（croniter 传 float 会按 UTC 解析差时区，必须用本地 datetime 进出）；`add()` 尊重调用方已判定的 FAILED 终态不再覆盖 | cron 行为从"立即跑一次+周期"变为"严格按 cron 到点才跑"；one_shot 与常规任务行为不变 |
| 2026-10-01 | 工厂简览日志：QueueTaskBase 新增 `_log_factories_summary()`，run() 构建工厂后输出单行 `[Factories] N 个: name_prefix(x count,active max_active[,one_shot][,cron=…][,march]) …`，作为启动第一条汇总。原来散在 `_build_factories` 里的逐条 `[Factory]` 日志删除，逐条详情由 `TaskQueue.add_factory` 保留 | 纯日志新增；调度逻辑不变 |
| 2026-10-01 | 配置折叠开关：每类任务新增 "{key}: Expanded"（**默认 True=展开**），sub_configs 两级链控 Enabled→Expanded→详情（Count/Max Active/Next Trigger Delay/One Shot/Cron/extra_config）。Enabled=False 全收起；Enabled=True 时由 Expanded 决定详情显隐。旧配置文件里的 Expanded: false（旧默认值迁移产物）已在 configs/UnifiedQueue.json 手工翻为 true | 新增 bool 默认 True（展开）；Config.verify_config 自动迁移旧配置文件缺失键；_build_factories 不读 Expanded，调度行为不变 |
| 2026-10-04 | ADB 手势集成：`ADBInteraction` 新增手势方法（scroll_page/fling/scroll_horizontal/pinch_in/pinch_out/zoom/two_finger_gesture/drag/long_click/double_click/swipe_points），原 scroll(direction) 更名 **scroll_page** 避让 `BaseInteraction.scroll(x, y, count)` 滚轮契约（否则 ADB 设备上 scroll_relative 会把参数误读成 direction/percent/duration）；新增 `width/height` property 透写 `device_width/device_height`（DeviceManager do_start 重连时写 `.width/.height`，不透写则缓存陈旧）。`BaseInteraction` 补手势存根：不支持的后端安全降级（drag 默认委托 swipe）。`ExecutorOperation` 按 click 模式集成同一组手势：统一 `_resolve_point`（Box/0~1 相对/像素/元组）+ `_gesture` 分发（调试框 + reset_scene + after_sleep + 不支持时告警跳过返回 False） | 新增方法默认不改变现有调用；`scroll_relative`/`scroll` 滚轮行为 100% 兼容；老 `swipe`/`click` 路径未动 |
| 2026-10-04 | u2 3.7.0 兼容修复（真机联调发现）：① `_gesture` 打包规则——点序列手势（swipe_points/two_finger_gesture）的坐标必须打包成**单个元组参数**或**每点一个元组**下发，禁止拍平成标量位置参数（会顶掉后面的 duration 形参报 got multiple values）；② `ADBInteraction.pinch_in/out` 改走 `u2()` 根 UiObject（u2 3.x 把 pinch 从 Device 挪到 UiObject，但 server 端 pinchIn/pinchOut RPC 仍在，真机验证可用）；③ `two_finger_gesture` 的 `gesture` RPC 已被 u2 server 移除（-32601），改为从四点向量推导 pinch_in/pinch_out（跨度收拢=捏合/撑开=张开，percent 按跨度比折算），非缩放双指轨迹不再支持 | swipe/drag/long_click/double_click/swipe_points 调用面不变；two_finger_gesture 语义收窄为缩放类双指；真机 127.0.0.1:16416 全部 11 项手势验证通过 |
| 2026-10-08 | 注册机制 JSON 化：业务定义从 `registrations/reg_*.py`（15 个文件 + `register_task_type`/`TASK_REGISTRY`）外置为 `configs/task_config.json` 单文件双段（`task_types` 定义段 + `machines` 实例段，多设备/多应用/多分身 schema 预留 `adb_serial`/`user_id`，本期只消费第一条 enabled 链）。新增 `task_type_map.TASK_TYPE_MAP`（type→类，代码侧唯一映射）与 `config_loader/`（解析 + 覆盖链 task→defaults→params.default + 启动即抛 `TaskConfigError`）；`UnifiedQueue` 直接继承 `QueueTaskBase` 并覆写 `_queue_global_params()` 钩子（基类默认仍读 GUI 配置），`GenericQueueTask` 注册表删除；用户在旧面板的调值（Hunt Monster count=10 等）由迁移脚本写入实例段，`Expanded` 展示态丢弃 | 调度器（TaskQueue/TaskFactory）零改动；JSON 驱动的工厂经冒烟验证 10/10 任务 DONE；老 GUI 配置 UnifiedQueue.json 废弃删除；webui 只需读写 task_config.json |
| 2026-10-15 | 分身用户启动支持：`DeviceManager.adb_start_package(package, user_id=None)` 双分支——None/0 走原 monkey（100% 兼容），非零走 `pm list users` 状态检查（未运行 `am start-user` 拉起）→ `cmd package resolve-activity --user` 解析启动 Activity → `am start --user -n`（monkey 不支持 --user，参考 src/sg/test.py）；新增 `adb_stop_package`（`am force-stop [--user]`）、`adb_ensure_user_running`、`adb_resolve_launch_activity`；`DeviceManager` 新增 `self.user_id`（默认 0，`__init__`/`update_capture`/`ensure_capture` 从 adb 配置读取）。`config_loader` 生效链解析 `package`/`user_id`/`after_done_user_id`（非负整数校验，缺省 0）存入 `app_info`；`src/config.py` 启动时把生效链 `user_id` 注入 adb 配置（解析失败回退 0 不阻断）。`QueueTaskBase.run()` 收尾新增 `_after_queue_done()` 钩子（仅 all_done 且非用户停止时触发，异常只记日志；默认空操作）；`UnifiedQueue` 覆写：`after_done_user_id` 非 0 且 ≠ 当前 user 时 `force-stop` 关当前应用 → `am start --user` 启动目标用户，成功后更新 `dm.user_id` 跟随新用户 | 全部新增配置默认 0=关闭，默认行为与原来完全一致；monkey 老路径 100% 兼容；非 ADB 环境/分身未安装时记日志跳过不阻断 |
| 2026-10-20 | 任务唯一 id（5.3）：`task_types[]` 每条新增 `id`（snake_case 唯一标记）与 `estimated_seconds`（预估单次处理秒数，默认 0=未知，预留）。实例条目改为按 id 引用定义段（`{id, enabled, params{仅覆盖值}}`），count/max_active/one_shot/cron 等与默认一致的覆盖字段全部删除回退定义段；loader 校验 id 唯一/引用存在/id-type 一致，旧 type 引用仍兼容（反查补 id）。加载后 entry 携派生字段 `id`/`estimated_seconds`。Qt（TaskConfigEditorTab）与 web（task_config_editor.html）编辑器同步：校验器镜像 id 规则，实例卡按 id 反查定义段渲染，insert/reset 走瘦身条目，类型重命名不再触碰实例（id 引用稳定），新增 id 重命名（同步实例）与预估耗时编辑 | 旧 type 引用 100% 兼容；主配置+3 个 profiles 已迁移（备份 *.pre-id.bak）；删除 entries 冗余字段后调度行为不变（覆盖链语义本就支持） |
| 2026-10-20 | 执行耗时统计（5.4）：`TaskQueue._do_interaction` 以 `time.perf_counter` 对每次真实交互计时（RUNNING→返回，RETRY 等待/重排间隔不计），按 `TaskFactory.type_id`（=定义段 id）聚合进 `execution_samples`（deque，窗口 20，无限 count 场景防增长）；`TaskQueue` 保持纯逻辑零 IO。新增 `src/sg/helper/execution_time_stats.py`（ExecutionTimeStats：读+合并+滚动均值窗口 10+原子写 .tmp/.bak）；`QueueTaskBase.run()` 收尾新增 `_on_queue_stopped()` 钩子（所有停止路径统一触发，默认空操作），`UnifiedQueue` 覆写为把队列样本合并写入 `configs/task_excute_time.json`（`{"version":1,"types":{id:{avg,samples,max_keep}}}`），统计失败只记日志不阻断。旧均值按 (samples-1) 个等值样本参与合并实现滚动稀释。`TaskFactory` 新增 `type_id`/`estimated_seconds` 字段并透写任务实例 | type_id 缺失（未走 JSON 工厂）不统计；统计文件缺失/损坏按空表处理；默认不改变任何调度行为 |
| 2026-10-21 | 定义段拆分双文件（5.6）：`task_types` 从 `task_config.json` 拆出到 `configs/task_type.json`，结构 `[{"package": "com.got.china", "task_types": [...]}, …]`（定义段跟软件/package 绑定）；`task_config.json` 只剩 `{version, machines}` 实例段。loader 新增 `load_type_document()`（分组解析，package 重复即抛）与 `pick_package_types()`（按生效链 app 的 package 取定义段，缺组即抛），`parse_document(doc, type_groups=None)` 二参（缺省自动读定义文件），`load(path, type_path=None)` 双文件签名。迁移脚本 `scripts/split_task_type_config.py`（备份 *.pre-split.bak）。Qt/web 编辑器双文件加载渲染：类型定义页按 package 分组下拉编辑，实例渲染的定义查找收敛到当前链 package；校验器镜像双文件规则（分组内 type/id 唯一 + 跨组唯一 + app 引用组存在）。方案重写为 v2 `{version, package, tasks:[{id, params}]}`：仅存当前链启用条目（app 级配置，与 user 无关），应用按目标用户任务范围交集覆盖（范围内启用+参数覆盖/范围外停用/方案独有条目忽略），v1 旧全量方案兼容读取；存方案提供同 package 已有方案下拉覆盖。任务实例页新增批量多选启用（users→tasks 仅写 id+enabled+params）与一键重置（当前包/用户全部任务停用+覆盖字段删除+参数清空回定义段默认）。`tools/task_config_server.py` POST /api/task_config 接受 `{config, types}` 双文件原子写回 | loader 输出与拆分前基线逐字节等价（21 types/21 tasks）；调度器零改动；单文件 load() 缺省参数老调用 100% 兼容；webui 需同时读写两份 JSON |
|2026-10-23|多用户任务轮转模式（5.7）：`task_config.json` 顶层新增 `rotation_mode`（`task_flow`=任务间流转[默认] / `user_rotation`=完全轮转[5.5 老模式]），`load_document` 校验合法值（非法抛 `TaskConfigError`）、缺失补默认，`parse_document` 随链透传。**任务间流转**：`UnifiedQueue._build_factories` 把全部 enabled 链的启用任务合并进同一个 TaskQueue 贯穿执行，`_rotation_yield_reason` 恒 None（不存在按 user 让位）；新增 `TaskQueue.before_interaction` 通用扩展点（`_do_interaction` 置 RUNNING 前调用，返回 falsy → 任务按 `before_interaction_retry_delay`[默认 5s] 延后重试不算失败，默认 None=零行为变化），`QueueTaskBase` 新增 `_setup_queue_hooks()` 装配钩子（默认空操作），UnifiedQueue 覆写为挂 `_switch_app_for_task`（按任务实例的 user_id/package 构造伪链配置复用 `_switch_app_for_user`，同 user 零开销、非 ADB 环境视为已在位）。**完全轮转**：行为与 5.5 完全一致（`_run_queue_cycle` 仅在 user_rotation 且多链时切链推进游标）。`IN_PROGRESS` 的 `check_completed` 需为纯时间判定（已核查全部覆写：ClaimStamina/ClaimWarehouseReward/WaveRide/BankSave/CesareFight 等均无 UI 交互），跨 user 合并队列才安全——新增覆写必须遵守。Qt（TaskConfigEditorTab 设备链页工具栏 `_on_rotation_mode_changed`）与 web（task_config_editor.html renderMachinesTab 下拉）双编辑器同步，两侧校验器镜像 rotation_mode 规则|默认 task_flow 但多链 task_flow 是**新调度语义**（老 5.5 用户升级后若有多链需手动切回 user_rotation）；单链两种模式行为与老版 100% 一致；`before_interaction=None` 时 TaskQueue 调度路径逐分支与老版等价；既有 43 个测试全绿（`make_queue` 测试工件补 `_rotation_mode` 默认值，过期 force-stop 断言随 10.22 行为更新）|
|2026-10-25|最大失败次数：`TaskFactory` 新增 `max_failures`（任务级上限，定义段 `defaults.max_failures`，0=回退队列级）与 `failed_count` 计数；`TaskQueue` 新增队列级 `max_failures`（user 级 `queue` 段 / GUI "Max Failures"，0=不限）。三个 FAILED 终态入口（FAILED 结果 / run_interaction 异常 / restart 超限）统一经 `_on_task_failed` → `factory._check_failures` 计数，达有效上限（工厂级>0 优先，否则队列级）即标 `factory.exhausted`——不再补建该类型、剩余 count 作废，`all_done()` 借既有 exhausted 路径收敛（不引入新收敛机制）。已建实例继续执行不受影响；one_shot/cron 工厂跳过计数（失败即消耗 finished_count，叠加会双重点火）。loader `DEFAULT_KEYS` 扩为 7 键，Qt（TaskConfigEditorTab defaults 行/实例摘要/队列卡片）与 web（task_config_editor.html DKEYS/defaultsGrid/queue 卡）双编辑器镜像同步；迁移脚本 `scripts/add_max_failures_key.py`（备份 *.pre-maxfail.bak）| 默认 0=行为与老版完全一致；exhausted 收敛复用 2026-09-30 机制；TestMaxFailures 7 项 + 既有 43 测试全绿；轮转冒烟脚本顺带补 5.7 遗留 `_rotation_mode` 桩与 `rotation_mode` 配置字段、断言对齐 10.22 不再 force-stop|
|2026-10-30|事件驱动调度（性能优化）：`TaskQueue` 新增 `wake_callback`（状态流转点 `_bump()` 触发，回调异常吞掉记 debug）+ `version`（对外观感变化单调计数，UI 门控）+ `next_wakeup_time()`（SCHEDULED=trigger_time / PENDING=max(next_retry_time,now) / IN_PROGRESS=estimated_finish_time，paused/DONE/FAILED/RUNNING 跳过，返回最早候选或 None）；新增 `_set_status()` 统一状态赋值入口（赋值+O(1) IN_PROGRESS 计数同步+`_bump`），队列内 11 处 `task.status` 直赋值全部迁移，`_count_in_progress` 改 dict O(1) 读；`_check_stalled_factories` 签名改 `(self, now)` 并修复真 bug（旧实现按 tick 未 pick 到任务时的 user_id=None 过滤，user_id=0 工厂全被跳过、卡死永难解除——补建归属本就依赖 `factory.user_id`（create 时盖章），与 tick 参数无关），复杂度 O(F×N)→O(N+F)。`QueueTaskBase` 主循环从固定 `sleep(tick_interval)` 改事件驱动：`threading.Condition` + `_wake_flag` 竞态保护自管等待（框架 `TaskExecutor.sleep` 被 notify 后会重新武装剩余时长，无法提前取消，必须自管），`queue.wake_callback = self._notify_wake`，`exit_event.bind_condition(self._wake_cond)` 获得 100ms 级停止响应（ok `ExitEvent.set()` 会 notify_all 绑定的 Condition）；每次 tick 后按 `next_wakeup_time()` 计算 `wait = max(min_sleep, min(next_ts-now, max_idle_sleep))`；新增配置 "Max Idle Sleep"(30s 兜底) / "Min Sleep"(0.05s 防忙等)；`_update_info` 按 `queue.version` 门控（缺失回退全量刷新），run() finally 强制刷终态。`TestUserRotation` 的 `__new__` 测试工件补 `_wake_cond` 等最小属性集 + mock queue 补 `next_wakeup_time` 桩 | 调度语义（状态机/trigger 硬约束/失败策略/one_shot/cron/轮转钩子/快照字段）零变化；`Tick Interval` 键保留但不再驱动节奏（JSON/GUI 兼容留置）；新增配置默认值即老行为等价兜底；既有 43+ 测试全绿（86 tests OK），微基准：march 饱和路径 N=10000 每tick 8.06ms→3.24ms（~2487x，O(N²)→O(N)）、stalled 扫描 F=100 N=10000 43.5ms→0.87ms、_count_in_progress O(N)→O(1) |
|2026-11-13|任务历史状态（5.8）：新增 `src/sg/helper/task_history_store.py`（TaskHistoryStore：`configs/task_history.json` 读写，key=`machine/package/user{uid}/{type_id}`，字段 date/executed_today/succeeded_today/failed_today/last_params/last_success_time/last_failure_time/failure_count(累计跨天)/last_failure_reason，读时自动日切（date 非今天清当天字段留累计），原子写 .tmp/.bak）。**记录无条件执行**：`TaskQueue` 新增 `history_callback`（签名 `(task, success, error)`，4 个真实终态点触发——`_check_in_progress` DONE + `_do_interaction` 两处 FAILED + `_handle_restart_requested` 超限 FAILED，异常吞掉记 debug），UnifiedQueue 挂 `_on_task_history`（extra_config 快照作 last_params，type_id 缺失不记录，失败只记日志）+ `_on_queue_stopped` 兜底 flush；RETRY/IN_PROGRESS/用户中途停止不记账。**判断**（记录与判断分离，开关只门控判断）：`_build_factories` 调 `_apply_history_check`——总开关 `queue.history_check`（**user 级** queue 段，与 continue_after_failure 同段，缺省 True 非布尔抛；Qt/web 均在任务实例页队列设置卡，不放设备链工具栏）关闭该 user 全部不判断；任务级 `defaults.history_check`（DEFAULT_KEYS 扩为 8 键自动进覆盖链，缺一即抛）关闭该任务不判断；cron 豁免；count≤0（无限）豁免；one_shot/24h 间隔（next_trigger_delay≥86400）今天成功≥1 即标 exhausted（工厂仍 add_factory——all_done() 对无任务无工厂返回 False，直接不建会卡主循环）；次数型剩余=count−今天成功次数，≤0 exhausted，>0 收敛 count（失败不占额度，下次启动补差额）；参数不做一致性判断（仅留档，想重跑关任务开关）。迁移脚本 `scripts/add_history_check_key.py`（备份 *.pre-hist.bak）；Qt（DKEYS/defaults 卡 bool_row"判断历史"/实例摘要"不判断历史"/队列设置卡总开关 `_queue_changed` 写 user queue 段）与 web（task_config_editor.html DKEYS/defaultsGrid/statsLine/queueCard+user 卡队列行 makeSwitch/校验器 queue.history_check 布尔规则/新建任务默认段）双编辑器镜像 | 新配置缺省 True=判断开启但无历史记录时行为与老版完全一致（无记录→全量跑）；TaskQueue 回调默认 None 零行为；调度语义零变化；新增 18 项测试（TestTaskHistory）+ 既有 87 项全绿；真实配置冒烟：hunt_monster count=15→13（今天成功 2 次）、count=0 豁免、one_shot 成功即 exhausted |
|2026-11-29|历史判断跨天重构（5.9）：原实现建队列时一次性收敛（exhausted/count 收敛），跨天后判断永久失效——当天跑满的任务跨天不再恢复。改为**两层判定**：①建队列预收敛不变（exhausted 不建任务，队列快速收敛不空转）；②新增**执行时懒判定**——`_setup_history_lazy_gate` 包装 `before_interaction`（链式顺序 lazy_gate→log_capture.begin→switch_app，判定不过根本不切应用），任务被 pick 后按"当时"当天历史再判一次（`_history_gate` 公共判定核心，预收敛与懒判定共用口径），跨天日切清零后自动放行；同天已跑满 → 设 `queue._hook_retry_delay` 为距次日 00:00 秒数（`_next_midnight_delay`），任务延后到午夜重试不空转。TaskQueue 配套：`_hook_retry_delay`（钩子拒绝时可指定本次延后时长，消费后重置为 before_interaction_retry_delay 默认）+ `rollover_callback`/`_check_day_rollover`（tick 第 7 步，本地 (tm_yday,tm_year) 翻转时对每个 exhausted 工厂调回调）。UnifiedQueue `_on_day_rollover`：仅处理带 `_history_cfg/_history_entry` 的工厂（工厂构建时挂引用，豁免任务不挂），恢复 exhausted/failed_count/count=entry 原值/submitted=0/initial_filled=False 后按新一天历史重新收敛——失败上限 exhausted（无 _history_entry）不受影响；one_shot 昨夜 23:59 成功跨天后会复活重跑（符合"跨天重新判断"语义）。`_apply_history_check` 日志改"跨天后自动恢复"提示 | 预收敛口径/记录口径零变化；`_hook_retry_delay=None` 与 `rollover_callback=None` 时调度路径与老版逐分支等价；112 项测试全绿（新增 TestDayRollover 4 项：懒判定拦截并定午夜、跨天放行、exhausted 工厂复活、失败上限 exhausted 不动）；端到端冒烟：one_shot 当天跑满→exhausted→跨天→rollover 复活（submitted/initial_filled 重置）→懒判定放行 |
|2026-11-23|失败任务完整日志（5.8.1）：新增 `src/sg/helper/task_failure_log.py`——`TaskLogCaptureHandler`（挂 ok logger，只收 TaskExecutor 线程日志行，begin/end/dump，环形缓冲 2000 行，未开窗不采集）+ `TaskFailureLog`（`configs/task_failure_log.jsonl` JSON Lines，**同 key 覆盖**：append 读盘建 {key: entry} 表，同一任务失败用最新记录覆盖旧的防重复，全量原子重写 .tmp/.bak）+ `fmt_ts`（epoch→`YYYY-MM-DD HH:MM:SS` 可读格式，幂等：字符串原样返回）。采集窗口：UnifiedQueue `_setup_log_capture` 包装 `queue.before_interaction`（链式调用原切分身钩子后开窗），终态回调 `_on_task_history` 收窗——失败终态把缓冲 dump 为 `full_log` 字段连同 task_history 口径条目（时间已转可读）追加落盘；成功不写失败日志。`TaskHistoryStore.record` 时间字段改存可读格式（判断逻辑只依赖当天计数，无行为影响）。Qt `_bind_card` bool 调度键（requires_march_queue/one_shot/history_check）缺省回填改取定义段默认值（瘦身条目缺键时 history_check 显示选中而非误显未选）| 记录/判断口径零变化；新增 handler 默认未开窗零采集；108 项测试全绿（TestTaskHistory 21 项含 TestFailureLog 3 项）；端到端冒烟：真实 ok logger 开窗采集 2 行任务日志→失败落盘 full_log 完整、时间可读 |

**变更前必问**：

1. 这是所有任务都会用到的通用能力吗？是才改基类。
2. 单元素老调用是否 100% 兼容？
3. 是否引入新的默认行为？必须向后兼容。
4. 业务特例是否被误抽上来？特例留在任务文件。
