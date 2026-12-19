"""大模型补充审查（OpenAI 兼容 chat/completions，默认 DeepSeek）。

职责：找出规则库未覆盖的条款风险（补充项）。
约束：
- 模型自报的 quote/页码不可信，全部交给 pipeline 做原文引用校验后再入报告；
- 任何异常（未配置 key、网络超时、返回非 JSON）都降级为规则-only，不阻断任务。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Sequence

import uuid

import httpx

from ..config import Settings
from ..rules import Rule
from ..split import Clause

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "你是中国法下的合同风险审查助手。用户会给出按页切分的合同条款和一份已覆盖的风险类型清单。"
    "请只补充规则清单未覆盖、但对签署方明显不利的条款风险。"
    "要求：1) quote 必须从给定条款原文中逐字复制一个连续片段（10~120字），不得改写；"
    "2) page_no 填该条款所在页码；3) level 只能是 high/medium/low；"
    "4) 不要重复规则清单已覆盖的风险；5) 只输出 JSON："
    '{"risks":[{"rule_id":"LLM","level":"high","title":"简短标题","quote":"原文片段",'
    '"page_no":1,"reason":"为什么有风险","fix":"修改建议"}]}。没有补充风险时 risks 为空数组。'
)


def llm_configured(settings: Settings) -> bool:
    """是否配置了文本大模型（有 base_url + api_key + model）。"""
    return bool(settings.llm_base_url and settings.llm_api_key and settings.llm_model)


def _rules_brief(rules: Sequence[Rule], limit_chars: int = 3500) -> str:
    """把规则库压缩成「编号|场景|等级|标题|说明」清单，控制提示词长度。"""
    lines = [
        f"{r.id}|{r.scenario}|{r.severity}|{r.title}|{r.explain[:60]}" for r in rules
    ]
    return "\n".join(lines)[:limit_chars]


def _clauses_brief(clauses: Sequence[Clause], scenario: str, limit_chars: int) -> str:
    """将条款拼成带「页码 + 条款号」前缀的输入文本，超长截断（保留前部条款）。"""
    header = f"合同场景：{scenario}\n条款列表（[第N页 #条款号] 原文）：\n"
    parts: list[str] = []
    size = len(header)
    for c in clauses:
        line = f"[第{c.page_no}页 #{c.idx}] {c.text}\n"
        if size + len(line) > limit_chars:
            break
        parts.append(line)
        size += len(line)
    return header + "".join(parts)


def _parse_json_content(content: str) -> list[dict[str, Any]] | None:
    """从模型输出中提取 JSON（容忍 ```json 代码块与前后杂谈）。"""
    if not content:
        return None
    text = content.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    risks = data.get("risks")
    if not isinstance(risks, list):
        return None
    return [item for item in risks if isinstance(item, dict)]


_RANDOM_SESSION_ID = str(uuid.uuid4())


def _random_session_id() -> str:
    """进程内复用一个随机会话 ID，供 opencode go 网关路由。"""
    return _RANDOM_SESSION_ID


def _post_chat(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
) -> httpx.Response:
    """实际 HTTP 调用封装（单独一层便于测试替换，不影响其他 httpx 使用方）。"""
    return httpx.post(url, headers=headers, json=payload, timeout=timeout)


def review_with_llm(
    clauses: Sequence[Clause],
    rules: Sequence[Rule],
    scenario: str,
    settings: Settings,
    feedback: str | None = None,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """调用大模型做补充审查。

    feedback：引用校验失败后的重试提示（要求 quote 逐字复制原文），仅重试时传入。
    返回 (risks, None) 或 (None, degrade_reason)；不抛异常。
    """
    if not llm_configured(settings):
        return None, "llm_not_configured"

    rules_text = _rules_brief(rules)
    clause_budget = max(2000, settings.llm_max_input_chars - len(rules_text) - 500)
    clauses_text = _clauses_brief(clauses, scenario, clause_budget)
    if not clauses_text.strip():
        return None, "llm_no_input"

    user_content = (
        f"已覆盖的风险类型清单（rule_id|场景|等级|标题|说明）：\n{rules_text}\n\n"
        f"{clauses_text}"
    )
    if feedback:
        user_content += "\n\n【重试要求】" + feedback

    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": settings.llm_model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
    }
    # opencode go 网关需要 x-opencode-session 路由头；配置为空时用进程内随机会话
    session_id = settings.llm_session_id or _random_session_id()
    headers = {"Authorization": f"Bearer {settings.llm_api_key}", "x-opencode-session": session_id}

    try:
        resp = _post_chat(url, headers, payload, settings.llm_timeout_seconds)
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        logger.warning("LLM review failed: %s", type(exc).__name__)
        return None, "llm_error"

    items = _parse_json_content(str(content or ""))
    if items is None:
        logger.warning("LLM review returned unparsable content")
        return None, "llm_bad_output"
    return items, None
