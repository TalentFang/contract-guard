"""模型补充审查相关测试：调用、JSON 解析、引用校验（防幻觉）、去重合并、端到端。"""

from __future__ import annotations

import json

import pytest

from app.parse import PageText
from app.rules import load_rules, rules_by_id
from app.services import review
from app.services.pipeline import _merge_findings, _verify_llm_findings
from app.split import split_clauses


class _FakeResponse:
    def __init__(self, payload: dict | str, status: int = 200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import httpx

            raise httpx.HTTPStatusError(
                "error", request=httpx.Request("POST", "http://x"), response=httpx.Response(self.status_code)
            )

    def json(self):
        return self._payload


def _chat_response(content: str) -> _FakeResponse:
    return _FakeResponse({"choices": [{"message": {"content": content}}]})


def _sample_clauses():
    pages = [
        PageText(page_no=1, text="第一条 押金5000元，租赁期满后押金不予退还。"),
        PageText(page_no=2, text="第二条 因本合同发生的争议提交甲方所在地仲裁委员会仲裁。"),
    ]
    return pages, split_clauses(pages)


def test_review_with_llm_not_configured(settings_env):
    clauses = _sample_clauses()[1]
    raw, degrade = review.review_with_llm(clauses, load_rules(), "租房", settings_env)
    assert raw is None and degrade == "llm_not_configured"


def test_review_with_llm_parses_fenced_json(settings_env, monkeypatch):
    settings_env.llm_api_key = "test-key"
    captured = {}

    def fake_post(url, headers, payload, timeout):
        captured["url"] = url
        captured["json"] = payload
        content = (
            "```json\n"
            + json.dumps(
                {
                    "risks": [
                        {
                            "rule_id": "LLM",
                            "level": "high",
                            "title": "仲裁条款不利",
                            "quote": "因本合同发生的争议提交甲方所在地仲裁委员会仲裁",
                            "page_no": 2,
                            "reason": "仲裁成本高",
                            "fix": "改为诉讼管辖",
                        }
                    ]
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        return _chat_response(content)

    monkeypatch.setattr(review, "_post_chat", fake_post)
    clauses = _sample_clauses()[1]
    raw, degrade = review.review_with_llm(clauses, load_rules(), "租房", settings_env)
    assert degrade is None and raw and len(raw) == 1
    assert captured["url"].endswith("/chat/completions")
    assert captured["json"]["model"] == settings_env.llm_model
    assert "[第2页" in captured["json"]["messages"][1]["content"]


def test_review_with_llm_degrades_on_error_and_bad_output(settings_env, monkeypatch):
    settings_env.llm_api_key = "test-key"
    clauses = _sample_clauses()[1]

    monkeypatch.setattr(
        review, "_post_chat", lambda *a, **k: _FakeResponse({"error": "x"}, status=500)
    )
    raw, degrade = review.review_with_llm(clauses, load_rules(), "租房", settings_env)
    assert raw is None and degrade == "llm_error"

    monkeypatch.setattr(review, "_post_chat", lambda *a, **k: _chat_response("抱歉，我无法回答"))
    raw, degrade = review.review_with_llm(clauses, load_rules(), "租房", settings_env)
    assert raw is None and degrade == "llm_bad_output"


def test_verify_llm_findings_filters_hallucinated_quotes_and_fixes_page():
    pages = [
        PageText(page_no=1, text="第一条 押金5000元，租赁期满后押金不予退还。"),
        PageText(page_no=2, text="第二条 乙方在合同期内不得以任何理由提前退租。"),
    ]
    rules_map = rules_by_id(load_rules())
    raw = [
        {
            "rule_id": "LLM",
            "level": "high",
            "title": "不得提前退租",
            "quote": "乙方在合同期内不得以任何理由提前退租",  # 正确在第 2 页，但模型报 1
            "page_no": 1,
            "reason": "限制乙方退租权",
            "fix": "增加提前退租通知期及押金处理约定",
        },
        {
            "rule_id": "LLM",
            "level": "高",
            "title": "模型编造的条款",
            "quote": "甲方可以单方面随时涨租50%",  # 原文没有 → 必须丢弃
            "page_no": 1,
            "reason": "x",
            "fix": "y",
        },
        {
            "rule_id": "Z01",
            "level": "中",  # 有匹配规则时以规则等级为准
            "quote": "租赁期满后押金不予退还",
            "page_no": 1,
        },
    ]
    out = _verify_llm_findings(raw, pages, rules_map)
    assert len(out) == 2
    first = out[0]
    assert first["page_no"] == 2  # 自动纠正到真实页码
    assert first["quote"] == "乙方在合同期内不得以任何理由提前退租"
    second = out[1]
    assert second["rule_id"] == "Z01"
    assert second["level"] == "high"
    assert second["title"] == rules_map["Z01"].title
    assert second["reason"] and second["fix"]


def test_merge_findings_dedupes_same_rule_or_overlapping_quote():
    rule_findings = [
        {
            "rule_id": "Z01",
            "level": "high",
            "title": "房东不退还押金",
            "quote": "租赁期满后押金不予退还",
            "page_no": 1,
            "reason": "规则说明",
            "fix": "规则建议",
        }
    ]
    llm_findings = [
        {
            "rule_id": "Z01",
            "level": "high",
            "title": "模型标题",
            "quote": "押金不予退还",
            "page_no": 1,
            "reason": "更长的模型说明",
            "fix": "",
        },
        {
            "rule_id": "LLM",
            "level": "medium",
            "title": "不同风险",
            "quote": "甲方所在地人民法院管辖",
            "page_no": 2,
            "reason": "r",
            "fix": "f",
        },
    ]
    merged = _merge_findings(rule_findings, llm_findings)
    assert len(merged) == 2
    # 规则优先保留：quote/title/reason/fix 不被模型覆盖
    assert merged[0]["quote"] == "租赁期满后押金不予退还"
    assert merged[0]["title"] == "房东不退还押金"
    assert merged[0]["reason"] == "规则说明"
    assert merged[1]["rule_id"] == "LLM"


def test_end_to_end_with_llm_supplement(client, settings_env, rental_payload, monkeypatch):
    settings_env.llm_api_key = "test-key"

    def fake_post(url, headers, payload, timeout):
        content = json.dumps(
            {
                "risks": [
                    {
                        "rule_id": "LLM",
                        "level": "medium",
                        "title": "模型编造条款",
                        "quote": "本合同不存在的编造条款内容",
                        "page_no": 1,
                        "reason": "幻觉",
                        "fix": "无",
                    },
                    {
                        "rule_id": "LLM",
                        "level": "medium",
                        "title": "租期起止与续租约定",
                        "quote": "自2026年1月1日起至2026年12月31日止",
                        "page_no": 1,
                        "reason": "未约定续租与涨租上限",
                        "fix": "补充续租提前通知及租金涨幅上限",
                    },
                ]
            },
            ensure_ascii=False,
        )
        return _chat_response(content)

    monkeypatch.setattr(review, "_post_chat", fake_post)
    resp = client.post(
        "/api/v1/jobs",
        data={"text_payload": json.dumps(rental_payload, ensure_ascii=False)},
    )
    created = resp.json()
    job_id = created["job_id"]
    headers = {"X-Job-Token": created["access_token"]}
    data = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
    assert data["status"] == "done"
    report = data["report"]
    titles = " ".join(r["title"] for r in report["risks"])
    assert "模型编造条款" not in titles  # 幻觉引用被丢弃
    assert "租期起止与续租约定" in titles

    from app import db
    from app.models import Job

    with db.get_session_factory()() as session:
        job = session.get(Job, job_id)
        assert job.engine_mode == "rule+llm"
        assert job.degrade_reason is None
