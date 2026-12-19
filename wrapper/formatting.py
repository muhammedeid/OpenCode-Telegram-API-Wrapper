"""Formatting, delta computation, attachment download, and SSE helpers."""

import json
from pathlib import Path
from typing import Any

from wrapper.config import (
    DOWNLOADS_DIR,
    MAX_INLINE_FILE_BYTES,
    MAX_PDF_EXTRACT_CHARS,
    MAX_PDF_PAGES,
    TEXT_EXTENSIONS,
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


def extract_pdf_text(
    path: Path,
    *,
    max_pages: int = MAX_PDF_PAGES,
    max_chars: int = MAX_PDF_EXTRACT_CHARS,
) -> str:
    """Extract text from a PDF file using pypdf, returning '' on failure or empty PDFs."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        chunks: list[str] = []
        total_len = 0
        for idx, page in enumerate(reader.pages[:max_pages], start=1):
            text = (page.extract_text() or "").strip()
            if not text:
                continue
            section = f"--- Page {idx} ---\n{text}"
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
    parts: list[str] = []
    for m in _incoming_messages(messages):
        text = (getattr(m, "text", None) or "").strip()
        if text:
            parts.append(text)

        if getattr(m, "file", None) is not None or getattr(m, "document", None) is not None:
            DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
            saved = await client.download_media(m, file=str(DOWNLOADS_DIR))
            if saved:
                path = Path(saved)
                if path.suffix.lower() == ".pdf":
                    pdf_text = extract_pdf_text(path)
                    if pdf_text:
                        parts.append(
                            f"📎 **PDF:** `{path.name}` (saved to `{path}`)\n\n{pdf_text}"
                        )
                    else:
                        parts.append(f"📎 **File:** `{path.name}` (saved to `{path}`)")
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
