"""规则库包：对外导出加载与匹配接口。"""

from .engine import (
    RULES_PATH,
    Rule,
    RuleHit,
    detect_scenario,
    load_rules,
    match_rules,
    rules_by_id,
)

__all__ = [
    "RULES_PATH",
    "Rule",
    "RuleHit",
    "detect_scenario",
    "load_rules",
    "match_rules",
    "rules_by_id",
]
