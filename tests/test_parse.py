"""文件解析测试：PDF 文本层、扫描件 OCR、图片与异常处理。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.parse import ParseError, extract_pages, normalize_ocr_subjects, ocr_available
from app.config import Settings


def _write_text_pdf(path: Path, pages: list[str]) -> None:
    import fitz

    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((72, 72), text, fontname="china-s", fontsize=12)
    doc.save(str(path))
    doc.close()


def _write_scanned_pdf(path: Path, text: str) -> None:
    """先用文本 PDF 渲染成图片，再生成无文本层的「扫描件」PDF。"""
    import fitz

    src = fitz.open()
    page = src.new_page()
    page.insert_text((72, 72), text, fontname="china-s", fontsize=18)
    png = page.get_pixmap(dpi=200).tobytes("png")
    src.close()

    doc = fitz.open()
    pg = doc.new_page()
    pg.insert_image(pg.rect, stream=png)
    doc.save(str(path))
    doc.close()


def test_pdf_text_layer_keeps_page_numbers(tmp_path, settings_env):
    pdf = tmp_path / "text.pdf"
    _write_text_pdf(pdf, ["第一条 押金5000元，租赁期满后押金不予退还。", "第二条 甲方有权随时收回房屋。"])
    pages = extract_pages(pdf, "text.pdf", settings_env)
    assert [p.page_no for p in pages] == [1, 2]
    assert all(p.source == "text" for p in pages)
    assert "押金" in pages[0].text
    assert "随时收回房屋" in pages[1].text


def test_pdf_exceeding_max_pages_rejected(tmp_path, settings_env):
    settings_env.max_pages = 1
    pdf = tmp_path / "long.pdf"
    _write_text_pdf(pdf, ["第一页", "第二页"])
    with pytest.raises(ParseError, match="页数超过上限"):
        extract_pages(pdf, "long.pdf", settings_env)


def test_corrupted_pdf_rejected(tmp_path, settings_env):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.4 not a real pdf")
    with pytest.raises(ParseError, match="无法打开 PDF"):
        extract_pages(bad, "bad.pdf", settings_env)


def test_unsupported_extension_rejected(tmp_path, settings_env):
    txt = tmp_path / "a.txt"
    txt.write_text("hello", encoding="utf-8")
    with pytest.raises(ParseError, match="仅支持"):
        extract_pages(txt, "a.txt", settings_env)


def test_scanned_pdf_falls_back_to_ocr(tmp_path):
    settings = Settings(ocr_enabled=True, ocr_min_text_chars=40)
    if not ocr_available(settings):
        pytest.skip("RapidOCR 不可用")
    pdf = tmp_path / "scan.pdf"
    _write_scanned_pdf(pdf, "第一条 押金5000元，租赁期满后押金不予退还。")
    pages = extract_pages(pdf, "scan.pdf", settings)
    assert len(pages) == 1 and pages[0].source == "ocr"
    assert "押金" in pages[0].text and "不予退还" in pages[0].text


def test_image_upload_recognized(tmp_path):
    import fitz

    settings = Settings(ocr_enabled=True)
    if not ocr_available(settings):
        pytest.skip("RapidOCR 不可用")
    src = fitz.open()
    page = src.new_page()
    page.insert_text((72, 72), "租房押金不予退还", fontname="china-s", fontsize=24)
    img = tmp_path / "contract.png"
    img.write_bytes(page.get_pixmap(dpi=200).tobytes("png"))
    src.close()
    pages = extract_pages(img, "contract.png", settings)
    assert len(pages) == 1 and pages[0].source == "ocr"
    assert "押金" in pages[0].text


def test_ocr_subject_normalization_is_controlled():
    text = "申方应于三日内退还押金；己方逾期付款的，已方承担违约责任。"
    fixed = normalize_ocr_subjects(text)
    assert "甲方" in fixed and "乙方" in fixed
    assert "申方" not in fixed and "己方" not in fixed and "已方" not in fixed
    # 仅替换受控主体词，不触碰其他正文
    assert "押金" in fixed and "违约责任" in fixed


def test_text_layer_subject_words_not_rewritten(tmp_path, settings_env):
    """文本层原样保留；OCR 主体纠错不得作用到文本层或页码。"""
    pdf = tmp_path / "text-subject.pdf"
    _write_text_pdf(pdf, ["申方声明：本页为文本层原文，不得替换。"])
    pages = extract_pages(pdf, "text-subject.pdf", settings_env)
    assert len(pages) == 1 and pages[0].page_no == 1 and pages[0].source == "text"
    assert "申方" in pages[0].text and "甲方" not in pages[0].text


def test_ocr_subject_normalization_preserves_legitimate_jifang():
    """P2-2：OCR 主体纠错不得把合法的“己方原因/己方人员”改写成“乙方”。"""
    assert normalize_ocr_subjects("因己方原因造成损失的，由己方人员自行承担。") == (
        "因己方原因造成损失的，由己方人员自行承担。"
    )
    assert normalize_ocr_subjects("己方过错造成损失的，己方责任免除。") == (
        "己方过错造成损失的，己方责任免除。"
    )
    mixed = normalize_ocr_subjects("申方与己方签订合同；己方逾期付款的，已方承担违约责任。")
    assert "甲方" in mixed and "乙方" in mixed
    assert "申方" not in mixed and "己方" not in mixed and "已方" not in mixed
