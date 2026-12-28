# -*- coding: utf-8 -*-
"""
TaskHistoryStore —— task_history.json 的读写（任务历史状态持久化）。

文件形态（configs/task_history.json）：
    {
      "version": 1,
      "tasks": {
        "<machine>/<package>/user<uid>/<task_types[].id>": {
          "date": "2026-11-13",          # 记账日期（日切锚点）
          "executed_today": 3,           # 当天终态次数（成功+失败）
          "succeeded_today": 2,          # 当天成功次数
          "failed_today": 1,             # 当天失败次数
          "last_params": {"count": 5},   # 最近一次执行时的参数快照
          "last_success_time": 1763000000.0,   # 最近一次成功时间戳
          "last_failure_time": 1762999000.0,   # 最近一次失败时间戳
          "failure_count": 17,           # 累计失败次数（跨天累计，不清零）
          "last_failure_reason": "体力不足"    # 最近一次失败原因
        }
      }
    }

设计要点：
  - key = machine/package/user_id/task_id，与 TaskFactory 链标记一致，
    多设备/多应用/多分身天然隔离；task_id 是定义段唯一 id。
  - 本模块无业务知识，只做「记录 + 日切 + 原子写」；是否跳过任务、
    次数怎么收敛由 UnifiedQueue._build_factories 按配置判断。
  - 记录无条件执行（与 history_check 开关无关，开关只门控"判断"）。
  - 每次终态事件立即原子落盘：文件小、频率低，崩溃不丢账。
  - 读接口自动日切：date 非今天时当天字段清零（累计字段保留）。
"""
import datetime
import json
import os
from pathlib import Path

from src.sg.helper.task_failure_log import fmt_ts

DEFAULT_HISTORY_PATH = Path("configs") / "task_history.json"


class TaskHistoryStore:
    """task_history.json 的读写器：记录 + 日切 + 原子写。"""

    def __init__(self, path=DEFAULT_HISTORY_PATH):
        self.path = Path(path)
        self._load()

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------
    def _load(self):
        """
        读磁盘。缺文件 / 结构坏 / 条目类型不合法一律按空表处理
        （历史记录不阻断调度）。
        """
        data = None
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            data = None
        tasks = {}
        if isinstance(data, dict) and isinstance(data.get("tasks"), dict):
            for k, v in data["tasks"].items():
                if isinstance(k, str) and isinstance(v, dict):
                    tasks[k] = v
        self._data = {"version": 1, "tasks": tasks}

    # ------------------------------------------------------------------
    # key / 日切
    # ------------------------------------------------------------------
    @staticmethod
    def make_key(machine, package, user_id, task_id):
        """
        历史记录 key：machine/package/user{uid}/{task_id}。
        machine 可能缺省（单链老配置）→ 统一占位 "-"。
        """
        return f"{machine or '-'}/{package or '-'}/user{user_id or 0}/{task_id}"

    @staticmethod
    def _today():
        return datetime.date.today().isoformat()

    def _roll(self, rec):
        """
        日切：date 非今天时清零当天字段（date/当天三计数），
        累计字段（failure_count / last_*）保留。原地修改并返回。
        """
        if rec.get("date") != self._today():
            rec["date"] = self._today()
            rec["executed_today"] = 0
            rec["succeeded_today"] = 0
            rec["failed_today"] = 0
        return rec

    # ------------------------------------------------------------------
    # 读接口（UnifiedQueue 判断用）
    # ------------------------------------------------------------------
    def get(self, key):
        """
        取某任务的历史记录（已日切），未知 key 返回 None。
        返回副本：调用方改字段不影响内存表。
        """
        rec = self._data["tasks"].get(key)
        if rec is None:
            return None
        return dict(self._roll(rec))

    # ------------------------------------------------------------------
    # 记录 + 写
    # ------------------------------------------------------------------
    def record(self, key, params=None, success=False, error=None, ts=None):
        """
        记录一次终态事件（成功/失败），立即落盘。

        params   最近一次执行时的参数快照（dict，覆盖旧值）
        success  True=成功终态 / False=失败终态
        error    失败原因（成功时忽略）
        ts       事件时间戳（epoch 秒），缺省取当前时间；
                 落盘为可读格式 'YYYY-MM-DD HH:MM:SS'
        """
        import time as _time
        ts = float(ts if ts is not None else _time.time())
        readable = fmt_ts(ts)
        rec = self._data["tasks"].get(key)
        if not isinstance(rec, dict):
            rec = {
                "date": self._today(),
                "executed_today": 0,
                "succeeded_today": 0,
                "failed_today": 0,
                "last_params": {},
                "last_success_time": None,
                "last_failure_time": None,
                "failure_count": 0,
                "last_failure_reason": "",
            }
            self._data["tasks"][key] = rec
        self._roll(rec)

        rec["executed_today"] = int(rec.get("executed_today", 0) or 0) + 1
        rec["last_params"] = dict(params) if isinstance(params, dict) else {}
        if success:
            rec["succeeded_today"] = int(rec.get("succeeded_today", 0) or 0) + 1
            rec["last_success_time"] = readable
        else:
            rec["failed_today"] = int(rec.get("failed_today", 0) or 0) + 1
            # failure_count 累计跨天不清零（用户口径：两者都记）
            rec["failure_count"] = int(rec.get("failure_count", 0) or 0) + 1
            rec["last_failure_time"] = readable
            rec["last_failure_reason"] = str(error or "")
        self.save()
        return rec

    def save(self):
        """原子写：.tmp + os.replace，写前落 .bak。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if self.path.exists():
            try:
                os.replace(self.path, self.path.with_suffix(".bak"))
            except OSError:
                pass  # 备份失败不阻断主写
        os.replace(tmp, self.path)
        return True
