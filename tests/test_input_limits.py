"""M2 C 线 v1.1：全系统文本上限（200000/50000）配置校验与 HTTP/上传/管道对齐测试。"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.config import MAX_BLOCK_CHARS, MAX_TEXT_CHARS, Settings
from app.parse import PageText, extract_pages, truncate_pages


def test_system_text_limit_constants_and_config_cannot_exceed():
    assert MAX_TEXT_CHARS == 200000
    assert MAX_BLOCK_CHARS == 50000
    cfg = Settings(_env_file=None, max_text_chars=MAX_TEXT_CHARS, max_block_chars=MAX_BLOCK_CHARS)
    assert cfg.max_text_chars == 200000
    assert cfg.max_block_chars == 50000
    with pytest.raises(ValidationError):
        Settings(_env_file=None, max_text_chars=MAX_TEXT_CHARS + 1)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, max_block_chars=MAX_BLOCK_CHARS + 1)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, max_text_chars=1000, max_block_chars=1001)


def test_http_text_payload_rejects_above_system_limits(client, settings_env):
    assert settings_env.max_text_chars == MAX_TEXT_CHARS
    assert settings_env.max_block_chars == MAX_BLOCK_CHARS
    # 单块超过 50000
    over_block = client.post(
        "/api/v1/jobs",
        data={
            "text_payload": json.dumps(
                {
                    "blocks": [{"page_no": 1, "text": "x" * (MAX_BLOCK_CHARS + 1)}],
                    "filename": "a.txt",
                }
            )
        },
    )
    assert over_block.status_code == 400
    # 5 个合法块但总量超过 200000
    over_total = client.post(
        "/api/v1/jobs",
        data={
            "text_payload": json.dumps(
                {
                    "blocks": [
                        {"page_no": i + 1, "text": "y" * MAX_BLOCK_CHARS}
                        for i in range(5)
                    ],
                    "filename": "a.txt",
                }
            )
        },
    )
    assert over_total.status_code == 400
    # 恰好达到系统上限的输入应被接受（2 块 × 50000 = 100000 <= 200000）
    at_limit = client.post(
        "/api/v1/jobs",
        data={
            "text_payload": json.dumps(
                {
                    "blocks": [
                        {"page_no": 1, "text": "押金不退" + "x" * (MAX_BLOCK_CHARS - 4)},
                        {"page_no": 2, "text": "z" * MAX_BLOCK_CHARS},
                    ],
                    "filename": "a.txt",
                }
            )
        },
    )
    assert at_limit.status_code == 202, at_limit.text


def test_upload_extraction_truncates_to_system_caps(monkeypatch, settings_env, caplog):
    from app import parse as parse_mod

    chars = ["甲", "乙", "丙", "丁", "戊"]
    huge_pages = [
        PageText(page_no=i + 1, text=ch * (MAX_BLOCK_CHARS + 10000), source="text")
        for i, ch in enumerate(chars)
    ]
    monkeypatch.setattr(parse_mod, "_parse_pdf", lambda path, settings: huge_pages)
    with caplog.at_level(logging.WARNING, logger="app.parse"):
        pages = extract_pages("fake.pdf", "fake.pdf", settings_env)
    assert [len(p.text) for p in pages] == [MAX_BLOCK_CHARS] * 4 + [0]
    assert sum(len(p.text) for p in pages) == MAX_TEXT_CHARS
    assert "text truncated to system limits" in caplog.text
    assert "truncated_blocks=5" in caplog.text
    assert "truncated_total=1" in caplog.text
    # 日志只记录计数/长度，不泄露正文
    assert "甲" * 20 not in caplog.text
    assert "乙" * 20 not in caplog.text


def test_truncate_pages_respects_configured_tighter_limits(settings_env, caplog):
    settings_env.max_block_chars = 100
    settings_env.max_text_chars = 250
    pages = truncate_pages(
        [PageText(1, "a" * 200), PageText(2, "b" * 200), PageText(3, "c" * 200)],
        settings_env,
    )
    assert [len(p.text) for p in pages] == [100, 100, 50]
    assert "text truncated to system limits" in caplog.text


def test_pipeline_payload_truncates_total_and_logs_counts(settings_env, caplog):
    from app.services.pipeline import _pages_from_payload

    payload = {
        "blocks": [
            {"page_no": i + 1, "text": "丙" * MAX_BLOCK_CHARS}
            for i in range(5)
        ],
        "filename": "x.txt",
    }
    with caplog.at_level(logging.WARNING, logger="app.parse"):
        pages = _pages_from_payload(payload, settings_env)
    assert len(pages) == 5
    assert sum(len(p.text) for p in pages) == MAX_TEXT_CHARS
    assert [len(p.text) for p in pages] == [MAX_BLOCK_CHARS] * 4 + [0]
    assert "text truncated to system limits" in caplog.text
    assert "丙" * 20 not in caplog.text


def test_pipeline_files_truncates_aggregated_pages(monkeypatch, settings_env, caplog, tmp_path):
    from app.services import pipeline

    files = [tmp_path / f"fake-{i}.pdf" for i in range(5)]
    for f in files:
        f.write_bytes(b"%PDF-1.4\n")
    job = SimpleNamespace(file_path=json.dumps([str(f) for f in files]))

    def fake_extract(path, name, settings):
        return [PageText(page_no=1, text="丁" * MAX_BLOCK_CHARS, source="text")]

    monkeypatch.setattr(pipeline, "extract_pages", fake_extract)
    with caplog.at_level(logging.WARNING, logger="app.parse"):
        pages = pipeline._pages_from_files(job, settings_env)
    assert len(pages) == 5
    assert sum(len(p.text) for p in pages) == MAX_TEXT_CHARS
    assert [len(p.text) for p in pages] == [MAX_BLOCK_CHARS] * 4 + [0]
    assert "text truncated to system limits" in caplog.text
