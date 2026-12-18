"""任务处理流水线：解析 → 切分 → 场景识别 → 规则引擎 → 模型补充 → 引用校验 → 报告落库。

隐私：任务结束（成功/失败）后清空 job.payload；过期任务由 cleanup_expired 清理数据库与上传文件。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any, Sequence

from .. import db
from ..config import Settings, get_settings
from ..models import Job, Report, utcnow
from ..normalize import normalize_level, normalize_text, verify_quote
from ..parse import PageText, ParseError, extract_pages
from ..rules import Rule, detect_scenario, load_rules, match_rules, rules_by_id
from ..schemas import TextPayload
from ..split import Clause, split_clauses
from .review import llm_configured, review_with_llm

logger = logging.getLogger(__name__)

LEVEL_RANK = {"high": 0, "medium": 1, "low": 2}


def _job_paths(job: Job) -> list[Path]:
    """job.file_path 可能是单个路径或 JSON 路径数组（多文件上传）。"""
    if not job.file_path:
        return []
    try:
        raw = json.loads(job.file_path)
        if isinstance(raw, list):
            return [Path(str(x)) for x in raw if x]
    except (ValueError, TypeError):
        pass
    return [Path(job.file_path)]


def _remove_files(paths: Sequence[Path]) -> None:
    for p in paths:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            logger.warning("failed to remove file %s", p)


def _pages_from_payload(payload: dict[str, Any] | None, settings: Settings) -> list[PageText]:
    """从扩展上传的 text_payload 得到带页码文本块。"""
    if not payload:
        raise ParseError("缺少合同文本数据")
    try:
        data = TextPayload.model_validate(payload)
    except Exception as exc:  # pydantic ValidationError
        raise ParseError("text_payload 格式不正确") from exc
    if not data.blocks:
        raise ParseError("text_payload 中没有文本内容")
    if len(data.blocks) > settings.max_pages:
        raise ParseError(f"合同页数超过上限（最多 {settings.max_pages} 页）")
    blocks = sorted(data.blocks, key=lambda b: b.page_no)
    pages = [
        PageText(page_no=b.page_no, text=b.text.strip())
        for b in blocks
        if b.text and b.text.strip()
    ]
    if not pages:
        raise ParseError("text_payload 中没有有效文字")
    return pages


def _pages_from_files(job: Job, settings: Settings) -> list[PageText]:
    """解析上传的 PDF/图片文件（多个文件页码顺序累加）。"""
    paths = _job_paths(job)
    if not paths:
        raise ParseError("未找到上传文件，请重新上传")
    pages: list[PageText] = []
    for path in paths:
        if not path.exists():
            raise ParseError("上传文件已丢失，请重新上传")
        sub = extract_pages(path, path.name, settings)
        offset = pages[-1].page_no if pages else 0
        for item in sub:
            pages.append(PageText(page_no=offset + item.page_no, text=item.text, source=item.source))
        if len(pages) > settings.max_pages:
            raise ParseError(f"合同页数超过上限（最多 {settings.max_pages} 页）")
    if not pages:
        raise ParseError("未从文件中提取到任何文字")
    return pages


def _finding_from_hit(hit: Any) -> dict[str, Any]:
    """规则命中 → 报告风险项。"""
    r: Rule = hit.rule
    return {
        "rule_id": r.id,
        "level": r.severity,
        "title": r.title,
        "quote": hit.quote,
        "page_no": hit.page_no,
        "reason": r.explain,
        "fix": r.fix,
    }


def _match_quote(
    quote_raw: str,
    page_no: int | None,
    page_text: dict[int, str],
    all_pages: list[int],
) -> tuple[int, str] | None:
    """在页码文本中校验 quote（归一化匹配）；自报页码不对时全页兜底查找。"""
    candidate_pages = [page_no] if page_no in page_text else all_pages
    for pno in candidate_pages:
        verified = verify_quote(quote_raw, page_text[pno])
        if verified:
            return pno, verified
    if candidate_pages != all_pages:
        for pno in all_pages:
            if pno == page_no:
                continue
            verified = verify_quote(quote_raw, page_text[pno])
            if verified:
                return pno, verified
    return None


def _verify_llm_findings(
    raw: list[dict[str, Any]],
    pages: Sequence[PageText],
    rules_map: dict[str, Rule],
) -> list[dict[str, Any]]:
    """模型输出逐条做原文引用校验：quote 必须在某页原文中能匹配到，否则丢弃。

    页码优先用模型自报页码（存在才信）；不匹配则在全部页中找唯一匹配页。
    """
    page_text = {p.page_no: p.text for p in pages}
    all_pages = list(page_text.keys())
    out: list[dict[str, Any]] = []

    for item in raw:
        if not isinstance(item, dict):
            continue
        quote_raw = str(item.get("quote") or "").strip()
        if not quote_raw:
            continue
        page_no = item.get("page_no")
        try:
            page_no = int(page_no) if page_no is not None else None
        except (TypeError, ValueError):
            page_no = None

        matched = _match_quote(quote_raw, page_no, page_text, all_pages)
        if matched is None:
            continue

        pno, quote = matched
        rule_id = str(item.get("rule_id") or "").strip()[:16]
        rule = rules_map.get(rule_id) if rule_id and rule_id != "LLM" else None
        # 匹配到规则库条目时以规则等级为准；否则用模型自报等级
        level = rule.severity if rule else normalize_level(item.get("level") or "medium")
        title = str(item.get("title") or (rule.title if rule else "其他风险")).strip()[:80]
        reason = str(item.get("reason") or (rule.explain if rule else "")).strip()[:500]
        fix = str(item.get("fix") or (rule.fix if rule else "")).strip()[:500]
        out.append(
            {
                "rule_id": rule.id if rule else (rule_id or "LLM"),
                "level": level,
                "title": title or "其他风险",
                "quote": quote,
                "page_no": pno,
                "reason": reason,
                "fix": fix,
            }
        )
    return out


def _invalid_llm_quotes(raw: list[dict[str, Any]], pages: Sequence[PageText]) -> list[str]:
    """收集模型输出中无法在原文定位的 quote（用于重试提示）。"""
    page_text = {p.page_no: p.text for p in pages}
    all_pages = list(page_text.keys())
    bad: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        quote_raw = str(item.get("quote") or "").strip()
        if not quote_raw:
            continue
        try:
            page_no = int(item.get("page_no")) if item.get("page_no") is not None else None
        except (TypeError, ValueError):
            page_no = None
        if _match_quote(quote_raw, page_no, page_text, all_pages) is None:
            bad.append(quote_raw[:40])
    return bad


def _run_llm_review(
    clauses: Sequence[Clause],
    pages: Sequence[PageText],
    active_rules: Sequence[Rule],
    rules_map: dict[str, Rule],
    scenario: str,
    settings: Settings,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """模型审查 + 引用校验；有 quote 不匹配时带反馈重试一次。

    返回 (verified_findings, degrade_reason)；None 表示调用失败需降级。
    """
    raw, degrade = review_with_llm(clauses, active_rules, scenario, settings)
    if raw is None:
        return None, degrade
    verified = _verify_llm_findings(raw, pages, rules_map)
    bad = _invalid_llm_quotes(raw, pages)
    if bad:
        # 引用校验失败：要求模型逐字复制原文后重试一次；仍失败的条目丢弃
        feedback = (
            "上一轮输出中以下 quote 无法在条款原文中逐字匹配："
            + "；".join(f"「{q}」" for q in bad[:5])
            + "。请重新输出完整 JSON 数组：quote 必须逐字复制原文，不得改写或编造；"
            "无法找到原文依据的条目直接删除。"
        )
        raw2, _deg2 = review_with_llm(
            clauses, active_rules, scenario, settings, feedback=feedback
        )
        if raw2 is not None:
            verified = _verify_llm_findings(raw2, pages, rules_map)
    return verified, None


def _merge_findings(
    rule_findings: list[dict[str, Any]],
    llm_findings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """合并规则与模型结果：同规则或引用片段互相包含视为重复（规则优先）。

    重复时规则命中保留原文精确片段与标题，仅用模型补全缺失的 reason/fix。
    """
    merged: list[dict[str, Any]] = [dict(f) for f in rule_findings]
    for item in llm_findings:
        qn = normalize_text(item["quote"])
        dup_idx: int | None = None
        for i, ex in enumerate(merged):
            if ex["page_no"] != item["page_no"]:
                continue
            same_rule = item["rule_id"] not in ("", "LLM") and ex["rule_id"] == item["rule_id"]
            eqn = normalize_text(ex["quote"])
            overlap = bool(qn and eqn and (qn in eqn or eqn in qn))
            if same_rule or overlap:
                dup_idx = i
                break
        if dup_idx is None:
            merged.append(item)
        else:
            ex = merged[dup_idx]
            if not ex.get("reason") and item.get("reason"):
                ex["reason"] = item["reason"]
            if not ex.get("fix") and item.get("fix"):
                ex["fix"] = item["fix"]
    return merged


def _finalize_findings(findings: list[dict[str, Any]]) -> dict[str, Any]:
    """排序（等级 → 页码 → 原文）并分配 r1..rn 编号，返回 summary。"""
    findings.sort(
        key=lambda f: (LEVEL_RANK.get(f.get("level", "medium"), 1), f.get("page_no", 0), f.get("quote", ""))
    )
    for i, f in enumerate(findings, start=1):
        f["id"] = f"r{i}"
    summary = {
        "total_risks": len(findings),
        "high": sum(1 for f in findings if f["level"] == "high"),
        "medium": sum(1 for f in findings if f["level"] == "medium"),
        "low": sum(1 for f in findings if f["level"] == "low"),
    }
    return summary


def _fail(session, job: Job, message: str) -> None:
    """统一失败落库：记录用户可读错误、清理 payload、设置过期时间。"""
    settings = get_settings()
    job.status = "failed"
    job.stage = "failed"
    job.error = message
    job.expires_at = utcnow() + dt.timedelta(days=settings.retention_days)
    session.commit()


def process_job(job_id: str, settings: Settings | None = None) -> None:
    """执行一个审查任务（失败不抛出，状态落库为 failed）。"""
    settings = settings or get_settings()
    factory = db.get_session_factory()
    with factory() as session:
        job = session.get(Job, job_id)
        if job is None:
            return
        try:
            # 1) 解析：得到带页码的文本块
            job.status = "parsing"
            job.stage = "parsing"
            job.progress = 10
            job.started_at = utcnow()
            session.commit()
            if job.source == "text":
                pages = _pages_from_payload(job.payload, settings)
            else:
                pages = _pages_from_files(job, settings)
            job.page_count = len(pages)

            # 2) 切分条款 + 场景识别 + 规则引擎匹配
            job.status = "reviewing"
            job.stage = "reviewing"
            job.progress = 45
            session.commit()
            clauses = split_clauses(pages)
            if not clauses:
                raise ParseError("未从合同中切分出有效条款，请确认文件内容完整")
            scenario = job.scenario if job.scenario and job.scenario != "auto" else detect_scenario(clauses)
            job.scenario = scenario
            rules = load_rules()
            hits = match_rules(clauses, scenario=scenario, rules=rules)
            rule_findings = [_finding_from_hit(h) for h in hits]

            # 3) 模型补充审查（配置了 LLM 才调用；失败降级不阻断）
            llm_findings: list[dict[str, Any]] = []
            if llm_configured(settings):
                active_rules = [r for r in rules if r.scenario in (scenario, "通用")]
                llm_findings, degrade = _run_llm_review(
                    clauses, pages, active_rules, rules_by_id(rules), scenario, settings
                )
                if llm_findings is not None:
                    job.engine_mode = "rule+llm"
                    job.degrade_reason = None
                else:
                    llm_findings = []
                    job.engine_mode = "rule-only"
                    job.degrade_reason = degrade
            else:
                job.engine_mode = "rule-only"
                job.degrade_reason = "llm_not_configured"

            # 4) 合并、排序、生成报告
            findings = _merge_findings(rule_findings, llm_findings)
            summary = _finalize_findings(findings)
            existing = (
                session.query(Report).filter(Report.job_id == job.id).one_or_none()
            )
            if existing is None:
                session.add(Report(job_id=job.id, findings=findings, summary=summary))
            else:
                existing.findings = findings
                existing.summary = summary

            # 5) 完成：清空原文 payload，设置过期时间
            job.payload = None
            job.progress = 100
            job.status = "done"
            job.stage = "done"
            job.error = None
            job.finished_at = utcnow()
            job.expires_at = utcnow() + dt.timedelta(days=settings.retention_days)
            session.commit()
            logger.info(
                "job %s done: clauses=%s findings=%s engine=%s",
                job_id, len(clauses), len(findings), job.engine_mode,
            )
        except ParseError as exc:
            session.rollback()
            _fail(session, session.get(Job, job_id) or job, str(exc))
        except Exception:
            logger.exception("job %s failed", job_id)
            session.rollback()
            _fail(session, session.get(Job, job_id) or job, "处理失败，请稍后重试")


def cleanup_expired(settings: Settings | None = None) -> int:
    """删除已过期任务及其上传文件，返回删除任务数。"""
    settings = settings or get_settings()
    factory = db.get_session_factory()
    deleted = 0
    with factory() as session:
        now = utcnow()
        jobs = (
            session.query(Job)
            .filter(Job.expires_at.isnot(None), Job.expires_at <= now)
            .all()
        )
        for job in jobs:
            _remove_files(_job_paths(job))
            session.delete(job)
            deleted += 1
        session.commit()
    return deleted
