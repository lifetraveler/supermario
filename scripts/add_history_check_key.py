# -*- coding: utf-8 -*-
"""
迁移脚本（5.8 历史判断）：给 configs/task_type.json 全部任务定义段的
defaults 补 history_check 键（默认 True=参与历史判断），备份 *.pre-hist.bak。

用法：python scripts/add_history_check_key.py [type_path]
缺省 type_path = configs/task_type.json
"""
import json
import shutil
import sys
from pathlib import Path

DEFAULT_TYPE_PATH = Path("configs") / "task_type.json"


def main():
    type_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_TYPE_PATH
    groups = json.loads(type_path.read_text(encoding="utf-8"))
    changed = 0
    for g in groups:
        for t in g.get("task_types") or []:
            defaults = t.get("defaults")
            if not isinstance(defaults, dict):
                continue
            if "history_check" not in defaults:
                defaults["history_check"] = True
                changed += 1
    if changed:
        bak = type_path.with_suffix(type_path.suffix + ".pre-hist.bak")
        shutil.copy2(type_path, bak)
        type_path.write_text(
            json.dumps(groups, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    print(f"history_check 迁移完成: 补 {changed} 条定义 -> {type_path}")


if __name__ == "__main__":
    main()
