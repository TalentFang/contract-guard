#!/usr/bin/env python3
"""兼容入口：规则安全性能门禁已迁移到 tools/rules_perf.py（v1.1 2.0s/10.0s 常量）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.rules_perf import *  # noqa: E402,F401,F403
from tools.rules_perf import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
