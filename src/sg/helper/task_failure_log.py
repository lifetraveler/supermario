# -*- coding: utf-8 -*-
"""
TaskFailureLog —— 失败任务完整日志的采集与落盘（5.8.1）。

机制：
  - TaskLogCaptureHandler 挂到 ok 框架 logger，把 TaskExecutor 线程
    发出的日志行缓存进环形缓冲（单任务串行执行，TaskExecutor 线程
    的日志即"当前任务"日志；窗口由 UnifiedQueue 标记交互开始/结束）。
  - 任务失败终态时，UnifiedQueue 把缓冲 dump 到
    configs/task_failure_log.jsonl（JSON Lines，追加写；每行结构与
    task_history.json 的任务条目一致 + full_log 字段）。

文件形态（configs/task_failure_log.jsonl，每行一个 JSON 对象）：
    {
      "key": "machine1/com.got.china/user0/hunt_monster",
      "date": "2026-11-23",
      "executed_today": 1,
      "succeeded_today": 0,
      "failed_today": 1,
      "last_params": {"monster_level": 3},
      "last_success_time": null,
      "last_failure_time": "2026-11-23 14:32:01",
      "failure_count": 17,
      "last_failure_reason": "等待元素超时",
      "full_log": "2026-11-23 14:31:40,101 INFO TaskExecutor ..."
    }
"""
import datetime
import json
import logging
import os
import threading
from collections import deque
from pathlib import Path

DEFAULT_FAILURE_LOG_PATH = Path("configs") / "task_failure_log.jsonl"


class TaskLogCaptureHandler(logging.Handler):
    """
    任务日志采集 handler：只收 TaskExecutor 线程的日志行。

    UnifiedQueue 在每次交互开始调 begin() 清空缓冲、结束调 end()；
    期间 TaskExecutor 线程产生的日志全部进环形缓冲。
    """

    def __init__(self, capacity=2000):
        super().__init__(level=logging.INFO)
        self._buf = deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._capturing = False
        self.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(message)s"))

    def begin(self):
        """开始采集（清空旧缓冲）。"""
        with self._lock:
            self._buf.clear()
            self._capturing = True

    def end(self):
        """结束采集。"""
        with self._lock:
            self._capturing = False

    def dump(self):
        """取当前缓冲文本（采集期间也可调用，行序保证）。"""
        with self._lock:
            return "\n".join(self._buf)

    def emit(self, record):
        with self._lock:
            if not self._capturing:
                return
            try:
                self._buf.append(self.format(record))
            except Exception:
                pass  # 日志采集绝不拖垮调度


class TaskFailureLog:
    """
    失败日志落盘器：按 key 去重，同一任务的失败记录用最新覆盖旧的。

    文件形态仍是 JSON Lines（每行一个 JSON 对象），但同一 key 只保留
    最新一条：append 时读磁盘建 {key: entry} 表，覆盖后全量重写
    （原子写 .tmp/.bak）。文件小、失败频率低，重写成本可忽略。
    """

    def __init__(self, path=DEFAULT_FAILURE_LOG_PATH):
        self.path = Path(path)

    def _load(self):
        """读磁盘为 {key: entry} 表；坏行跳过，缺文件按空表。"""
        out = {}
        try:
            if self.path.exists():
                for line in self.path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue  # 坏行丢弃
                    if isinstance(obj, dict) and isinstance(obj.get("key"), str):
                        out[obj["key"]] = obj
        except OSError:
            pass
        return out

    def append(self, rec, full_log):
        """
        记录一次失败（key 相同则覆盖旧记录）。
        rec 是 task_history 口径的条目 dict（时间字段为可读格式），
        full_log 是完整日志文本。写失败只抛给调用方（由 UnifiedQueue
        吞掉记日志）。
        """
        entry = dict(rec)
        entry["full_log"] = full_log or ""
        key = entry.get("key")
        if not key:
            return
        table = self._load()
        table[key] = entry
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            "".join(json.dumps(v, ensure_ascii=False) + "\n"
                    for v in table.values()),
            encoding="utf-8",
        )
        if self.path.exists():
            try:
                os.replace(self.path, self.path.with_suffix(".bak"))
            except OSError:
                pass
        os.replace(tmp, self.path)


def fmt_ts(ts):
    """
    epoch 秒 → 本地可读时间 'YYYY-MM-DD HH:MM:SS'；None 原样。
    幂等：传入已是可读格式的字符串时原样返回（store 落盘可读格式后，
    失败日志条目组装时会二次 fmt）。
    """
    if ts is None:
        return None
    s = str(ts)
    if not _is_number(ts):
        return s
    return datetime.datetime.fromtimestamp(float(ts)).strftime(
        "%Y-%m-%d %H:%M:%S")


def _is_number(v):
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False
