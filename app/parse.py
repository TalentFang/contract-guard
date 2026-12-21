"""文件解析：PDF 文本层（PyMuPDF）→ 低文本页走 RapidOCR（CPU）→ 可选 VLM 兜底。

输出按页记录文本与页码（1-based），页码只来源于此，不信任模型自报页码。
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .config import MAX_BLOCK_CHARS, MAX_TEXT_CHARS, Settings, get_settings

logger = logging.getLogger(__name__)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
PDF_EXTS = {".pdf"}

_ocr_engine = None
_ocr_failed = False


class ParseError(Exception):
    """面向用户的解析错误（消息可直接展示）。"""


_IMAGE_MAGIC = (
    ("png", (b"\x89PNG\r\n\x1a\n",)),
    ("jpeg", (b"\xff\xd8\xff",)),
    ("webp", (b"RIFF",)),
    ("bmp", (b"BM",)),
)
_EXT_IMAGE_KIND = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp", ".bmp": "bmp"}


def _detect_image_kind(data: bytes) -> str | None:
    for kind, signatures in _IMAGE_MAGIC:
        if any(data.startswith(sig) for sig in signatures):
            if kind == "webp" and data[8:12] != b"WEBP":
                continue
            return kind
    return None


def validate_upload_bytes(data: bytes, ext: str, max_image_pixels: int = 50_000_000) -> None:
    """上传内容校验：magic bytes 与扩展名一致 + 图片像素上限（防伪装扩展名/解压炸弹）。"""
    if ext in PDF_EXTS:
        if not data.startswith(b"%PDF-"):
            raise ParseError("文件内容与扩展名不一致或已损坏（需要有效的 PDF 文件）")
        return
    expected = _EXT_IMAGE_KIND.get(ext)
    if expected is None:
        raise ParseError("仅支持 PDF、JPG、PNG、WEBP 格式的文件")
    detected = _detect_image_kind(data)
    if detected is None:
        raise ParseError("文件内容与扩展名不一致或已损坏（无法识别为有效图片）")
    if detected != expected:
        raise ParseError("文件内容与扩展名不一致或已损坏")
    from io import BytesIO

    from PIL import Image

    try:
        with Image.open(BytesIO(data)) as img:
            width, height = img.size
            fmt = (img.format or "").lower()
    except Exception as exc:
        raise ParseError("文件内容与扩展名不一致或已损坏（无法打开图片）") from exc
    if fmt and fmt != expected:
        raise ParseError("文件内容与扩展名不一致或已损坏")
    if width <= 0 or height <= 0 or width * height > max_image_pixels:
        raise ParseError(f"图片像素超过上限（最多 {max_image_pixels} 像素）")


@dataclass
class PageText:
    page_no: int  # 1-based
    text: str
    source: str = "text"  # text | ocr | vlm | mixed


def truncate_pages(pages: Sequence[PageText], settings: Settings) -> list[PageText]:
    """把解析结果按系统上限截断（单块 MAX_BLOCK_CHARS，总量 MAX_TEXT_CHARS）。

    日志只记录截断计数与字符数，不记录正文。HTTP 的 text_payload 超限返回 400，
    上传文件/OCR 提取内容则在进入 pipeline 前按同一上限截断。
    """
    block_limit = max(1, min(int(settings.max_block_chars), MAX_BLOCK_CHARS))
    text_limit = max(1, min(int(settings.max_text_chars), MAX_TEXT_CHARS))
    out: list[PageText] = []
    truncated_blocks = 0
    truncated_total = 0
    original_chars = 0
    kept_chars = 0
    remaining = text_limit
    for item in pages:
        original = item.text or ""
        original_chars += len(original)
        text = original
        if len(text) > block_limit:
            text = text[:block_limit]
            truncated_blocks += 1
        if len(text) > remaining:
            text = text[:remaining]
            truncated_total += 1
        remaining -= len(text)
        kept_chars += len(text)
        out.append(PageText(page_no=item.page_no, text=text, source=item.source))
    if truncated_blocks or truncated_total:
        logger.warning(
            "text truncated to system limits: truncated_blocks=%s truncated_total=%s "
            "original_chars=%s kept_chars=%s max_block_chars=%s max_text_chars=%s",
            truncated_blocks,
            truncated_total,
            original_chars,
            kept_chars,
            block_limit,
            text_limit,
        )
    return out


def _visible_len(text: str) -> int:
    return len(re.sub(r"\s+", "", text or ""))


# RapidOCR 对合同常见主体词的形近误识别（仅作用于 OCR 文本，不改文本层/页码）。
_OCR_SUBJECT_FIXES = (
    ("申方", "甲方"),
    ("已方", "乙方"),
)
# “己方”在“因己方原因/己方人员”等自指语境中是合法用语，不得无条件改写为“乙方”。
_JIFANG_SELF_AFTER = (
    "原因", "过错", "责任", "人员", "员工", "代表", "义务", "权利",
    "利益", "立场", "内部", "自己", "一方",
)


def _replace_ocr_jifang(match: re.Match[str], text: str) -> str:
    start, end = match.span()
    before = text[max(0, start - 2):start]
    after = text[end:end + 6]
    if re.search(r"(?:因|由|系|非|属于)$", before):
        return "己方"
    if after.startswith(_JIFANG_SELF_AFTER) or (
        after.startswith("的") and after[1:].startswith(_JIFANG_SELF_AFTER)
    ):
        return "己方"
    return "乙方"


def normalize_ocr_subjects(text: str) -> str:
    """对 OCR 文本做受控的主体词形近纠错，不改变页面结构与引用位置。"""
    for wrong, right in _OCR_SUBJECT_FIXES:
        text = text.replace(wrong, right)
    return re.sub(r"己方", lambda m: _replace_ocr_jifang(m, text), text)


def _get_ocr_engine():
    """惰性初始化 RapidOCR（onnxruntime CPU）；不可用时返回 None。"""
    global _ocr_engine, _ocr_failed
    if _ocr_failed:
        return None
    if _ocr_engine is None:
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            _ocr_engine = RapidOCR()
        except Exception as exc:  # pragma: no cover - 依赖缺失时
            _ocr_failed = True
            logger.warning("OCR unavailable: %s", type(exc).__name__)
            return None
    return _ocr_engine


def ocr_available(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    if not settings.ocr_enabled:
        return False
    return _get_ocr_engine() is not None


def vlm_available(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    key = settings.vlm_api_key or settings.llm_api_key
    base = settings.vlm_base_url or settings.llm_base_url
    return bool(key and base)


def _ocr_image_bytes(img_bytes: bytes, settings: Settings) -> str:
    engine = _get_ocr_engine() if settings.ocr_enabled else None
    if engine is None:
        return ""
    try:
        result, _elapse = engine(img_bytes)
    except Exception as exc:
        logger.warning("OCR failed: %s", type(exc).__name__)
        return ""
    if not result:
        return ""
    lines: list[str] = []
    for item in result:
        try:
            _box, text, score = item[0], item[1], float(item[2])
        except Exception:
            continue
        if score >= settings.ocr_min_score and str(text).strip():
            lines.append(str(text).strip())
    return "\n".join(lines)


def _vlm_transcribe(img_bytes: bytes, settings: Settings) -> str:
    """可选视觉模型 OCR 兜底（OpenAI 兼容 chat/completions）。"""
    import httpx

    key = settings.vlm_api_key or settings.llm_api_key
    base = (settings.vlm_base_url or settings.llm_base_url or "").rstrip("/")
    if not key or not base:
        return ""
    b64 = base64.b64encode(img_bytes).decode("ascii")
    payload = {
        "model": settings.vlm_model,
        "temperature": 0,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "请逐字转录图片中的合同文字，按阅读顺序输出，不要总结、不要添加任何解释。",
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64}"},
                    },
                ],
            }
        ],
    }
    try:
        resp = httpx.post(
            f"{base}/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json=payload,
            timeout=settings.llm_timeout_seconds,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        return content.strip() if isinstance(content, str) else ""
    except Exception as exc:
        logger.warning("VLM OCR failed: %s", type(exc).__name__)
        return ""


def _recognize_image(img_bytes: bytes, settings: Settings) -> tuple[str, str]:
    text = normalize_ocr_subjects(_ocr_image_bytes(img_bytes, settings))
    if _visible_len(text) >= 5:
        return text, "ocr"
    if vlm_available(settings):
        vlm_text = _vlm_transcribe(img_bytes, settings)
        if _visible_len(vlm_text) >= 5:
            return vlm_text, "vlm"
    return text, "ocr" if text else "none"


def _parse_pdf(path: Path, settings: Settings) -> list[PageText]:
    import pymupdf

    try:
        doc = pymupdf.open(str(path))
    except Exception as exc:
        raise ParseError("无法打开 PDF 文件，请确认文件完整且未损坏") from exc
    try:
        if getattr(doc, "needs_pass", False):
            raise ParseError("PDF 已加密，请移除密码后重新上传")
        if doc.page_count == 0:
            raise ParseError("PDF 中没有页面")
        if doc.page_count > settings.max_pages:
            raise ParseError(f"合同页数超过上限（最多 {settings.max_pages} 页）")

        pages: list[PageText] = []
        for i in range(doc.page_count):
            page = doc.load_page(i)
            try:
                text = page.get_text("text") or ""
            except Exception:
                text = ""
            source = "text"
            if _visible_len(text) < settings.ocr_min_text_chars:
                # 无文本层或文本过少：渲染成图片走 OCR / VLM
                try:
                    pix = page.get_pixmap(dpi=settings.ocr_dpi)
                    img_bytes = pix.tobytes("png")
                except Exception as exc:
                    logger.warning("render page failed: %s", type(exc).__name__)
                    img_bytes = b""
                if img_bytes:
                    rec_text, rec_source = _recognize_image(img_bytes, settings)
                    if _visible_len(rec_text) > _visible_len(text):
                        text, source = rec_text, rec_source
            pages.append(PageText(page_no=i + 1, text=text.strip(), source=source))

        if sum(_visible_len(p.text) for p in pages) == 0:
            raise ParseError(
                "未提取到文字：该文件可能是扫描件或图片 PDF，OCR 未识别出内容，请换更清晰的文件或照片"
            )
        return pages
    finally:
        doc.close()


def _parse_image(path: Path, settings: Settings) -> list[PageText]:
    try:
        img_bytes = path.read_bytes()
    except OSError as exc:
        raise ParseError("读取图片失败，请重新上传") from exc
    validate_upload_bytes(img_bytes, path.suffix.lower(), settings.max_image_pixels)
    text, source = _recognize_image(img_bytes, settings)
    if _visible_len(text) == 0:
        raise ParseError(
            "图片中未识别出文字：请确认照片清晰、文字完整，或改用可复制文字的 PDF"
        )
    return [PageText(page_no=1, text=text.strip(), source=source)]


def extract_pages(
    file_path: str | Path, filename: str = "", settings: Settings | None = None
) -> list[PageText]:
    """解析 PDF / 图片为带页码的文本块列表。"""
    settings = settings or get_settings()
    path = Path(file_path)
    ext = Path(filename or path.name).suffix.lower()
    if not ext:
        ext = path.suffix.lower()
    if ext in PDF_EXTS:
        pages = _parse_pdf(path, settings)
    elif ext in IMAGE_EXTS:
        pages = _parse_image(path, settings)
    else:
        raise ParseError("仅支持 PDF、JPG、PNG、WEBP 格式的文件")
    return truncate_pages(pages, settings)


def extract_pages_from_bytes(
    data: bytes, filename: str, settings: Settings | None = None
) -> list[PageText]:
    """从内存字节解析（转换接口用）：写入临时文件后复用 extract_pages。"""
    import tempfile

    suffix = Path(filename).suffix.lower() or ".pdf"
    with tempfile.NamedTemporaryFile(suffix=suffix) as fh:
        fh.write(data)
        fh.flush()
        return extract_pages(Path(fh.name), filename, settings)
