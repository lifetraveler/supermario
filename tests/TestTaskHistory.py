# -*- coding: utf-8 -*-
# 5.8 任务历史状态：记录 + 判断 回归测试
#
# 覆盖：
#   1. TaskHistoryStore：记录 / 日切 / 累计失败 / 原子写
#   2. TaskQueue.history_callback：DONE / 三处 FAILED 终态触发，
#      回调异常不拖垮调度
#   3. UnifiedQueue._apply_history_check 判断口径：
#      总开关 / 任务开关 / cron 豁免 / one_shot / 24h 间隔 /
#      count 收敛（剩余 = count − 今天成功）/ count=0 豁免
import datetime
import json
import logging
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from src.scheduler.task_queue import TaskFactory, TaskQueue
from src.scheduler.task_status import InteractionResult
from src.sg.helper.task_history_store import TaskHistoryStore
from src.sg.helper.task_failure_log import (
    TaskFailureLog, TaskLogCaptureHandler, fmt_ts,
)


class FakeTask:
    def __init__(self, take, name="FakeTask", **kwargs):
        self.take = take
        self.name = name
        self.checks = 0

    def after_init(self, executor=None, scene=None):
        pass

    def run_interaction(self):
        return self.take()

    def check_completed(self):
        self.checks += 1
        return True


def make_queue(results, count=3, **factory_kwargs):
    seq = {"i": 0}

    def take():
        i = seq["i"]
        seq["i"] += 1
        return results[i] if i < len(results) else results[-1]

    def make(*args, **kwargs):
        return FakeTask(take, name=f"Fake #{seq['i']}")

    factory = TaskFactory(
        task_class=make, count=count, name_prefix="Fake", **factory_kwargs
    )
    queue = TaskQueue(executor=mock.Mock(), app=mock.Mock(), scene=mock.Mock())
    queue.add_factory(factory)
    return queue, factory, seq


class TestHistoryStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "task_history.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_success_and_failure(self):
        store = TaskHistoryStore(self.path)
        key = TaskHistoryStore.make_key("m1", "pkg", 0, "t1")
        store.record(key, params={"count": 5}, success=True, ts=1000.0)
        store.record(key, params={"count": 5}, success=False, error="体力不足", ts=2000.0)
        rec = store.get(key)
        self.assertEqual(rec["executed_today"], 2)
        self.assertEqual(rec["succeeded_today"], 1)
        self.assertEqual(rec["failed_today"], 1)
        self.assertEqual(rec["failure_count"], 1)
        self.assertEqual(rec["last_params"], {"count": 5})
        # 时间字段落盘为可读格式（本地时区）
        self.assertEqual(rec["last_success_time"], fmt_ts(1000.0))
        self.assertEqual(rec["last_failure_time"], fmt_ts(2000.0))
        self.assertEqual(rec["last_failure_reason"], "体力不足")

    def test_persist_and_reload(self):
        store = TaskHistoryStore(self.path)
        key = TaskHistoryStore.make_key("m1", "pkg", 0, "t1")
        store.record(key, params={"a": 1}, success=True)
        store2 = TaskHistoryStore(self.path)
        rec = store2.get(key)
        self.assertEqual(rec["succeeded_today"], 1)
        self.assertEqual(rec["last_params"], {"a": 1})

    def test_day_rollover(self):
        store = TaskHistoryStore(self.path)
        key = TaskHistoryStore.make_key("m1", "pkg", 0, "t1")
        store.record(key, success=True)
        # 手工把 date 改成昨天再读：当天字段清零，累计保留
        store._data["tasks"][key]["date"] = "2020-01-01"
        store._data["tasks"][key]["failure_count"] = 7
        rec = store.get(key)
        self.assertEqual(rec["date"], datetime.date.today().isoformat())
        self.assertEqual(rec["succeeded_today"], 0)
        self.assertEqual(rec["executed_today"], 0)
        self.assertEqual(rec["failure_count"], 7)

    def test_corrupt_file_treated_empty(self):
        self.path.write_text("{broken", encoding="utf-8")
        store = TaskHistoryStore(self.path)
        self.assertEqual(store._data["tasks"], {})


class TestHistoryCallback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "task_history.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_done_fires_success(self):
        events = []
        queue, _, _ = make_queue([(InteractionResult.SUCCESS, 0)], count=1)
        queue.history_callback = lambda t, s, e: events.append((s, e))
        queue.start()
        for _ in range(5):
            queue.tick()
            time.sleep(0.01)
        self.assertEqual(events, [(True, None)])

    def test_failed_fires_with_error(self):
        events = []
        queue, _, _ = make_queue([(InteractionResult.FAILED, 0)], count=1)
        queue.history_callback = lambda t, s, e: events.append((s, e))
        queue.start()
        for _ in range(3):
            queue.tick()
            time.sleep(0.01)
        self.assertEqual(len(events), 1)
        self.assertFalse(events[0][0])

    def test_callback_exception_not_fatal(self):
        queue, _, _ = make_queue([(InteractionResult.SUCCESS, 0)], count=1)
        queue.history_callback = lambda t, s, e: 1 / 0
        queue.start()
        for _ in range(5):
            queue.tick()
            time.sleep(0.01)
        # 队列照常收敛：任务进 DONE
        self.assertTrue(queue.all_done())

    def test_no_callback_zero_behavior(self):
        queue, _, _ = make_queue([(InteractionResult.SUCCESS, 0)], count=1)
        queue.start()
        for _ in range(5):
            queue.tick()
            time.sleep(0.01)
        self.assertTrue(queue.all_done())


class _Entry(dict):
    """_apply_history_check 的最小 entry 桩（loader 输出条目是 dict）。"""

    def __init__(self, **kw):
        super().__init__(kw)


class TestApplyHistoryCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "task_history.json"
        self.store = TaskHistoryStore(self.path)
        self.uq = mock.Mock()
        self.uq._history_store = self.store
        from src.sg.tasks.queue.UnifiedQueue import UnifiedQueue
        self.uq._apply_history_check = UnifiedQueue._apply_history_check.__get__(self.uq)
        self.uq._history_gate = UnifiedQueue._history_gate.__get__(self.uq)

    def tearDown(self):
        self.tmp.cleanup()

    def _factory(self, count=5, one_shot=False, cron=None, delay=0.0):
        return TaskFactory(
            task_class=FakeTask, count=count, one_shot=one_shot,
            cron=cron, next_trigger_delay=delay, name_prefix="T",
        )

    def _run(self, factory, entry=None, cfg=None):
        entry = entry or _Entry(id="t1", name_prefix="T", history_check=True)
        cfg = cfg or {"machine": "m1", "package": "pkg", "user_id": 0,
                      "history_check": True}
        self.uq._apply_history_check(cfg, entry, factory)
        return factory

    def _record_success(self, n):
        key = TaskHistoryStore.make_key("m1", "pkg", 0, "t1")
        for _ in range(n):
            self.store.record(key, success=True)

    def test_global_switch_off_skips_all(self):
        self._record_success(3)
        f = self._factory(count=5, one_shot=True)
        f = self._run(f, cfg={"machine": "m1", "package": "pkg",
                              "user_id": 0, "history_check": False})
        self.assertFalse(f.exhausted)
        self.assertEqual(f.count, 5)

    def test_task_switch_off_skips(self):
        self._record_success(3)
        f = self._factory(count=5, one_shot=True)
        f = self._run(f, entry=_Entry(id="t1", name_prefix="T",
                                      history_check=False))
        self.assertFalse(f.exhausted)

    def test_one_shot_done_today_skipped(self):
        self._record_success(1)
        f = self._run(self._factory(count=1, one_shot=True))
        self.assertTrue(f.exhausted)

    def test_24h_interval_done_today_skipped(self):
        self._record_success(1)
        f = self._run(self._factory(count=5, delay=86400))
        self.assertTrue(f.exhausted)

    def test_count_converged_to_remaining(self):
        self._record_success(2)
        f = self._run(self._factory(count=5))
        self.assertFalse(f.exhausted)
        self.assertEqual(f.count, 3)

    def test_count_fully_consumed_skipped(self):
        self._record_success(5)
        f = self._run(self._factory(count=5))
        self.assertTrue(f.exhausted)

    def test_count_zero_unlimited_exempt(self):
        self._record_success(9)
        f = self._run(self._factory(count=0))
        self.assertFalse(f.exhausted)
        self.assertEqual(f.count, 0)

    def test_cron_exempt(self):
        self._record_success(9)
        f = self._run(self._factory(count=2, cron="0 9 * * *"))
        self.assertFalse(f.exhausted)
        self.assertEqual(f.count, 2)

    def test_no_history_full_count(self):
        f = self._run(self._factory(count=5))
        self.assertFalse(f.exhausted)
        self.assertEqual(f.count, 5)

    def test_failure_does_not_consume_count(self):
        key = TaskHistoryStore.make_key("m1", "pkg", 0, "t1")
        for _ in range(3):
            self.store.record(key, success=False, error="x")
        f = self._run(self._factory(count=5))
        self.assertFalse(f.exhausted)
        self.assertEqual(f.count, 5)


class TestDayRollover(unittest.TestCase):
    """5.9 跨天：执行时懒判定 + exhausted 工厂跨天恢复。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "task_history.json"
        self.store = TaskHistoryStore(self.path)
        self.uq = mock.Mock()
        self.uq._history_store = self.store
        from src.sg.tasks.queue.UnifiedQueue import UnifiedQueue
        self.uq._apply_history_check = UnifiedQueue._apply_history_check.__get__(self.uq)
        self.uq._history_gate = UnifiedQueue._history_gate.__get__(self.uq)
        self.uq._history_gate_for_task = UnifiedQueue._history_gate_for_task.__get__(self.uq)
        self.uq._on_day_rollover = UnifiedQueue._on_day_rollover.__get__(self.uq)
        self.uq._next_midnight_delay = UnifiedQueue._next_midnight_delay.__get__(self.uq)
        self.logs = []
        self.uq.log_info = lambda m: self.logs.append(m)

    def tearDown(self):
        self.tmp.cleanup()

    def _entry_cfg(self, count=5, one_shot=False, delay=0.0):
        return (_Entry(id="t1", name_prefix="T", history_check=True,
                       count=count, one_shot=one_shot,
                       next_trigger_delay=delay, cron=""),
                {"machine": "m1", "package": "pkg", "user_id": 0,
                 "history_check": True})

    def _mk_queue(self):
        queue = TaskQueue(executor=mock.Mock(), app=mock.Mock(),
                          scene=mock.Mock())
        queue.rollover_callback = self.uq._on_day_rollover
        return queue

    def test_lazy_gate_blocks_and_schedules_midnight(self):
        entry, cfg = self._entry_cfg(count=2, one_shot=True)
        factory = TaskFactory(task_class=FakeTask, count=2, one_shot=True,
                              name_prefix="T", type_id="t1")
        factory._history_cfg = cfg
        factory._history_entry = entry
        queue = self._mk_queue()
        self.uq.queue = queue

        # 今天已成功 1 次 → one_shot 应被懒判定拦截
        key = TaskHistoryStore.make_key("m1", "pkg", 0, "t1")
        self.store.record(key, success=True)

        task = mock.Mock()
        task.name = "T #1"
        task.factory_key = factory.key
        queue._find_factory = lambda t: factory
        ok = self.uq._history_gate_for_task(task)
        self.assertFalse(ok)
        # 延迟已设为距午夜（>0 且较大）
        self.assertGreater(queue._hook_retry_delay, 60)

    def test_lazy_gate_passes_after_day_rollover(self):
        entry, cfg = self._entry_cfg(count=2, one_shot=True)
        factory = TaskFactory(task_class=FakeTask, count=2, one_shot=True,
                              name_prefix="T", type_id="t1")
        factory._history_cfg = cfg
        factory._history_entry = entry
        queue = self._mk_queue()
        self.uq.queue = queue

        key = TaskHistoryStore.make_key("m1", "pkg", 0, "t1")
        self.store.record(key, success=True)
        # 模拟跨天：date 改成昨天（get() 日切清零 succeeded_today）
        rec = store_rec = self.store._data["tasks"][key]
        rec["date"] = "2020-01-01"

        task = mock.Mock()
        task.name = "T #1"
        queue._find_factory = lambda t: factory
        ok = self.uq._history_gate_for_task(task)
        self.assertTrue(ok)  # 跨天后放行

    def test_rollover_revives_exhausted_factory(self):
        entry, cfg = self._entry_cfg(count=3)
        factory = TaskFactory(task_class=FakeTask, count=3, name_prefix="T",
                              type_id="t1")
        factory._history_cfg = cfg
        factory._history_entry = entry
        # 今天跑满 → 预收敛 exhausted
        key = TaskHistoryStore.make_key("m1", "pkg", 0, "t1")
        for _ in range(3):
            self.store.record(key, success=True)
        self.uq._apply_history_check(cfg, entry, factory)
        self.assertTrue(factory.exhausted)

        # 跨天（date 翻成昨天 → 今天计数清零）→ rollover 复活
        self.store._data["tasks"][key]["date"] = "2020-01-01"
        self.assertTrue(self.uq._on_day_rollover(factory))
        self.assertFalse(factory.exhausted)
        self.assertEqual(factory.count, 3)
        self.assertEqual(factory.submitted, 0)
        self.assertFalse(factory.initial_filled)

    def test_rollover_keeps_non_history_exhausted(self):
        # 失败上限 exhausted（无 _history_entry）不被 rollover 动
        factory = TaskFactory(task_class=FakeTask, count=3, name_prefix="T")
        factory.exhausted = True
        self.assertFalse(self.uq._on_day_rollover(factory))
        self.assertTrue(factory.exhausted)


class TestFailureLog(unittest.TestCase):
    """5.8.1 失败日志：采集窗口 + jsonl 落盘 + 可读时间。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hist_path = Path(self.tmp.name) / "task_history.json"
        self.fail_path = Path(self.tmp.name) / "task_failure_log.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_handler_captures_only_when_open(self):
        h = TaskLogCaptureHandler()
        rec = logging.LogRecord(
            "ok", logging.INFO, "p", 1, "hello", None, None)
        h.emit(rec)
        self.assertEqual(h.dump(), "")  # 未开窗不采集
        h.begin()
        h.emit(rec)
        self.assertIn("hello", h.dump())
        h.end()
        h.emit(rec)
        self.assertEqual(h.dump().count("hello"), 1)  # 收窗后不采集

    def test_failure_log_written_on_failure(self):
        from src.sg.tasks.queue.UnifiedQueue import UnifiedQueue
        import json as _json
        store = TaskHistoryStore(self.hist_path)
        uq = mock.Mock(spec=UnifiedQueue)
        uq._history_store = store
        uq._failure_log = TaskFailureLog(self.fail_path)
        cap = TaskLogCaptureHandler()
        cap.begin()
        cap.emit(logging.LogRecord(
            "ok", logging.INFO, "p", 1, "步骤 [x] 失败", None, None))
        uq._log_capture = cap
        uq.log_info = lambda m: None
        uq._on_task_history = UnifiedQueue._on_task_history.__get__(uq)

        task = mock.Mock()
        task.type_id = "t1"
        task.machine = "m1"
        task.package = "pkg"
        task.user_id = 0
        task.extra_config = None
        uq._on_task_history(task, False, error="超时")

        lines = self.fail_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        entry = _json.loads(lines[0])
        self.assertEqual(entry["key"], "m1/pkg/user0/t1")
        self.assertEqual(entry["failed_today"], 1)
        self.assertEqual(entry["last_failure_reason"], "超时")
        self.assertIn("步骤 [x] 失败", entry["full_log"])
        self.assertIn("-", entry["last_failure_time"])  # 可读格式

        # 成功不写失败日志
        cap.begin()
        uq._on_task_history(task, True)
        self.assertEqual(len(self.fail_path.read_text(
            encoding="utf-8").strip().splitlines()), 1)

    def test_append_overwrites_same_key(self):
        fl = TaskFailureLog(self.fail_path)
        rec1 = {"key": "k1", "last_failure_time": fmt_ts(1000.0),
                "last_failure_reason": "旧错误"}
        rec2 = {"key": "k1", "last_failure_time": fmt_ts(2000.0),
                "last_failure_reason": "新错误"}
        rec3 = {"key": "k2", "last_failure_time": fmt_ts(3000.0),
                "last_failure_reason": "另一任务"}
        fl.append(rec1, "log1")
        fl.append(rec2, "log2")  # 同 key 覆盖
        fl.append(rec3, "log3")  # 不同 key 共存
        lines = self.fail_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 2)  # k1 被覆盖，只剩 2 条
        by_key = {json.loads(l)["key"]: json.loads(l) for l in lines}
        self.assertEqual(by_key["k1"]["last_failure_reason"], "新错误")
        self.assertIn("log2", by_key["k1"]["full_log"])
        self.assertNotIn("log1", by_key["k1"]["full_log"])
        self.assertEqual(by_key["k2"]["last_failure_reason"], "另一任务")


if __name__ == "__main__":
    unittest.main()
