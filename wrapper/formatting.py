"""Formatting, delta computation, attachment download, and SSE helpers."""

import json
import os
import re
import unicodedata
from pathlib import Path
from typing import Any

from wrapper.config import (
    DOWNLOADS_DIR,
    MAX_INLINE_FILE_BYTES,
    MAX_PDF_EXTRACT_CHARS,
    MAX_PDF_PAGES,
    TEXT_EXTENSIONS,
)

_ARABIC_PRES_RE = re.compile(r"[\uFB50-\uFDFF\uFE70-\uFEFF]")
_ARABIC_ANY_RE = re.compile(
    r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]"
)
_LTR_RUN_RE = re.compile(
    r"[A-Za-z0-9_./:@\\+-]+(?: [A-Za-z0-9_./:@\\+-]+)*"
)
_RTL_BRACKET_MIRROR = str.maketrans("()[]{}<>", ")(][}{><")
_LATIN_LIGATURES = str.maketrans(
    {
        "\ufb00": "ff",
        "\ufb01": "fi",
        "\ufb02": "fl",
        "\ufb03": "ffi",
        "\ufb04": "ffl",
        "\ufb05": "ft",
        "\ufb06": "st",
    }
)


def is_text_file(filename: str, data: bytes) -> bool:
    """Return True if a downloaded file should be inlined as UTF-8 text."""
    if len(data) > MAX_INLINE_FILE_BYTES or b"\x00" in data:
        return False
    lower_name = filename.lower()
    suffix = Path(lower_name).suffix
    if suffix in TEXT_EXTENSIONS or lower_name in {"dockerfile", ".gitignore", ".env"}:
        return True
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def _looks_in_progress(text: str) -> bool:
    """Return True if the bot message looks like a temporary progress indicator."""
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.endswith("...") or stripped.endswith("…"):
        return True
    lowered = stripped.lower()
    phrases = (
        "جاري",
        "لحظة",
        "ثواني",
        "بجهز",
        "بعمل",
        "ثانية",
        "خليني",
        "أشوف",
        "بشوف",
        "دقيقة",
        "استنى",
        "انتظر",
        "thinking",
        "generating",
        "preparing",
        "working on",
        "please wait",
        "one moment",
        "searching",
        "let me",
        "checking",
        "analyzing",
    )
    return any(phrase in lowered for phrase in phrases)


def _incoming_messages(messages: list[Any]) -> list[Any]:
    """Filter incoming bot messages with text or media in chronological order."""
    incoming = [
        m
        for m in messages
        if m
        and not getattr(m, "out", False)
        and (
            (getattr(m, "text", None) or "").strip()
            or getattr(m, "media", None) is not None
        )
    ]
    incoming.sort(key=lambda m: getattr(m, "id", 0))
    return incoming


def bot_messages_signature(messages: list[Any]) -> tuple[tuple[int, str, bool], ...]:
    """Build a comparable signature of incoming bot messages."""
    return tuple(
        (
            getattr(m, "id", 0),
            (getattr(m, "text", None) or "").strip(),
            getattr(m, "media", None) is not None,
        )
        for m in _incoming_messages(messages)
    )


def extract_latest_bot_turn(messages: list[Any]) -> list[Any]:
    """Return all incoming bot messages after the most recent outgoing message."""
    out_ids = [
        getattr(m, "id", 0)
        for m in messages
        if m and getattr(m, "out", False)
    ]
    if not out_ids:
        return _incoming_messages(messages)
    last_out_id = max(out_ids)
    return [
        m
        for m in _incoming_messages(messages)
        if getattr(m, "id", 0) > last_out_id
    ]


def collect_text_only(messages: list[Any]) -> str:
    """Join incoming bot text messages in chronological order."""
    return "\n\n".join(
        text
        for m in _incoming_messages(messages)
        if (text := (getattr(m, "text", None) or "").strip())
    )


def compute_stream_delta(emitted_text: str, current_text: str) -> tuple[str, str]:
    """Compute incremental text delta for live SSE streaming."""
    if not current_text:
        return ("", emitted_text)
    if emitted_text == "" and _looks_in_progress(current_text):
        return ("", emitted_text)
    if current_text.startswith(emitted_text) and len(current_text) > len(emitted_text):
        return (current_text[len(emitted_text) :], current_text)
    return ("", emitted_text)


def _fix_visual_rtl_line(line: str) -> str:
    """Convert a visual-order RTL PDF line into clean logical Arabic + LTR text."""
    raw = line.strip()
    if not raw:
        return ""
    raw = raw.translate(_LATIN_LIGATURES)
    raw = re.sub(r"[ \t]{4,}", "  |  ", raw)
    raw = re.sub(r"[ \t]{2,3}", " ", raw)
    if not _ARABIC_ANY_RE.search(raw):
        return unicodedata.normalize("NFKC", raw)

    # Reverse first while presentation ligatures (e.g. U+FEFB 'ﻻ') remain single codepoints
    rev = raw[::-1].translate(_RTL_BRACKET_MIRROR)
    norm = unicodedata.normalize("NFKC", rev)
    norm = _LTR_RUN_RE.sub(lambda m: m.group(0)[::-1], norm)
    norm = re.sub(r"[\u0660-\u0669]+", lambda m: m.group(0)[::-1], norm)
    # Restore Arabic combining marks that shift before their base letter upon reversal
    norm = re.sub(r"([\u064B-\u065F\u0670])([\u0621-\u064A])", r"\2\1", norm)
    return norm.strip()


def _is_transient_ack(text: str) -> bool:
    """Return True for short status/acknowledgment bubbles like 'working on it'."""
    stripped = text.strip()
    if not stripped or len(stripped) > 140:
        return False
    if _looks_in_progress(stripped):
        return True
    lowered = stripped.lower()
    ack_phrases = (
        "هرجعلك",
        "رجعت شغال",
        "سأعود",
        "i'll be back",
        "working on it",
        "getting back to you",
    )
    return any(phrase in lowered for phrase in ack_phrases)


def get_pdf_page_count(path: Path) -> int:
    """Return total page count of a PDF file, or 0 on error."""
    try:
        from pypdf import PdfReader

        return len(PdfReader(str(path)).pages)
    except Exception:
        return 0


def extract_pdf_text(
    path: Path,
    *,
    start_page: int = 1,
    end_page: int | None = None,
    max_pages: int = MAX_PDF_PAGES,
    max_chars: int = MAX_PDF_EXTRACT_CHARS,
) -> str:
    """Extract clean text from a PDF file using pypdf, fixing visual-RTL Arabic."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        total_pages = len(reader.pages)
        start_idx = max(0, start_page - 1)
        if start_idx >= total_pages:
            return ""
        if end_page is not None:
            stop_idx = min(total_pages, max(start_idx + 1, end_page))
        else:
            stop_idx = min(total_pages, start_idx + max_pages)

        chunks: list[str] = []
        total_len = 0
        for idx, page in enumerate(reader.pages[start_idx:stop_idx], start=start_idx + 1):
            raw_text = (page.extract_text() or "").strip()
            if not raw_text:
                continue

            if _ARABIC_PRES_RE.search(raw_text):
                layout_text = page.extract_text(extraction_mode="layout") or ""
                lines = [
                    fixed
                    for line in layout_text.splitlines()
                    if (fixed := _fix_visual_rtl_line(line))
                ]
                cleaned_text = "\n".join(lines).strip()
            else:
                cleaned_text = unicodedata.normalize("NFKC", raw_text)
                cleaned_text = re.sub(r"\n{3,}", "\n\n", cleaned_text).strip()

            if not cleaned_text:
                continue
            section = f"#### Page {idx}\n\n{cleaned_text}"
            chunks.append(section)
            total_len += len(section)
            if total_len >= max_chars:
                break

        combined = "\n\n".join(chunks).strip()
        if len(combined) > max_chars:
            return combined[:max_chars].rstrip() + "\n\n... [PDF text truncated]"
        return combined
    except Exception:
        return ""


async def format_bot_messages(client: Any, messages: list[Any]) -> str:
    """Format incoming bot text messages and download/inline any attached files."""
    auto_extract_pdf = os.getenv("AUTO_EXTRACT_PDF", "false").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    incoming = _incoming_messages(messages)
    while (
        len(incoming) >= 2
        and getattr(incoming[0], "media", None) is None
        and _is_transient_ack((getattr(incoming[0], "text", None) or "").strip())
    ):
        incoming.pop(0)

    parts: list[str] = []
    for m in incoming:
        text = (getattr(m, "text", None) or "").strip()
        if text:
            parts.append(text)

        file_obj = getattr(m, "file", None)
        if file_obj is not None or getattr(m, "document", None) is not None:
            DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
            saved: str | None = None
            orig_name = getattr(file_obj, "name", None) if file_obj is not None else None
            orig_size = getattr(file_obj, "size", None) if file_obj is not None else None
            if isinstance(orig_name, str) and orig_name.strip():
                candidate = DOWNLOADS_DIR / Path(orig_name).name
                if candidate.is_file() and (
                    orig_size is None or candidate.stat().st_size == orig_size
                ):
                    saved = str(candidate)

            if saved is None:
                saved = await client.download_media(m, file=str(DOWNLOADS_DIR))

            if saved:
                path = Path(saved)
                if path.suffix.lower() == ".pdf":
                    if auto_extract_pdf:
                        pdf_text = extract_pdf_text(path)
                        if pdf_text:
                            parts.append(
                                f"---\n### 📎 PDF: `{path.name}`\n"
                                f"> Saved to: `{path}`\n\n{pdf_text}"
                            )
                            continue
                    pages = get_pdf_page_count(path)
                    page_label = (
                        f" ({pages} page{'s' if pages != 1 else ''})"
                        if pages > 0
                        else ""
                    )
                    file_uri = path.resolve().as_uri()
                    parts.append(
                        f"---\n📎 **PDF Attachment{page_label}:** [{path.name}]({file_uri})\n"
                        f"> Open the link above to view the formatted PDF, or type `!pdf` (e.g. `!pdf 1-2`) to read extracted text in chat."
                    )
                    continue

                data = path.read_bytes()
                if is_text_file(path.name, data):
                    decoded = data.decode("utf-8", errors="replace")
                    lang = path.suffix.lstrip(".")
                    parts.append(
                        f"📎 **File:** `{path.name}` (saved to `{path}`)\n"
                        f"```{lang}\n{decoded}\n```"
                    )
                else:
                    parts.append(f"📎 **File:** `{path.name}` (saved to `{path}`)")

    return "\n\n".join(parts)


def sse_chunk(
    completion_id: str,
    created_ts: int,
    model_name: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
) -> str:
    """Format an OpenAI-compatible SSE chat.completion.chunk payload."""
    payload = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created_ts,
        "model": model_name,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
