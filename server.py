import asyncio
import io
import json
import os
import re
import secrets
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator, Union

import uvicorn
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from telethon import TelegramClient
from telethon.sessions import StringSession

BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
MAX_INLINE_FILE_BYTES = 200_000
MAX_TELEGRAM_TEXT = 4000
MAX_ZIP_FILE_BYTES = 2 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 15 * 1024 * 1024
IGNORED_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".next",
    "dist",
    "build",
    ".idea",
    ".vscode",
    "downloads",
    "coverage",
    ".cache",
    ".turbo",
    "target",
    "bin",
    "obj",
}
SENSITIVE_EXACT_NAMES = {
    ".env",
    "id_rsa",
    "id_ed25519",
    "credentials.json",
    "secrets.json",
}
SENSITIVE_SUFFIXES = {
    ".session",
    ".session-journal",
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".kdbx",
    ".sqlite",
    ".db",
}
SKIP_BINARY_SUFFIXES = {
    ".zip",
    ".tar",
    ".gz",
    ".7z",
    ".rar",
    ".exe",
    ".dll",
    ".mp4",
    ".mov",
    ".avi",
    ".iso",
    ".dmg",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".woff",
    ".woff2",
    ".ttf",
}
TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".json",
    ".yaml",
    ".yml",
    ".html",
    ".css",
    ".scss",
    ".sql",
    ".sh",
    ".ps1",
    ".bat",
    ".xml",
    ".csv",
    ".toml",
    ".ini",
    ".cfg",
    ".env",
    ".java",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
    ".go",
    ".rs",
    ".rb",
    ".php",
    ".dockerfile",
    ".gitignore",
}
load_dotenv(BASE_DIR / ".env")


def _load_telegram_config() -> tuple[int, str, str]:
    """Load and validate Telegram API credentials and target bot username."""
    raw_api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()
    bot_username = os.getenv("BOT_USERNAME", "").strip()

    if not raw_api_id or raw_api_id.startswith("PUT_YOUR_"):
        raise RuntimeError(
            "TELEGRAM_API_ID is missing or still a placeholder in .env"
        )
    if not api_hash or api_hash.startswith("PUT_YOUR_"):
        raise RuntimeError(
            "TELEGRAM_API_HASH is missing or still a placeholder in .env"
        )
    if not bot_username or bot_username.startswith("PUT_YOUR_"):
        raise RuntimeError(
            "BOT_USERNAME is missing or still a placeholder in .env"
        )

    try:
        api_id = int(raw_api_id)
    except ValueError as exc:
        raise RuntimeError("TELEGRAM_API_ID must be an integer") from exc

    return api_id, api_hash, bot_username


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Start Telethon client on startup and disconnect cleanly on shutdown."""
    api_id, api_hash, bot_username = _load_telegram_config()
    session_string = os.getenv("TELEGRAM_SESSION_STRING", "").strip()
    bot_reset_command = os.getenv("BOT_RESET_COMMAND", "").strip()
    wrapper_api_key = os.getenv("WRAPPER_API_KEY", "").strip()

    session_target: Union[StringSession, str] = (
        StringSession(session_string)
        if session_string
        else str(BASE_DIR / "instinct_session")
    )
    client = TelegramClient(session_target, api_id, api_hash)
    await client.start()

    app.state.tg_client = client
    app.state.bot_username = bot_username
    app.state.bot_reset_command = bot_reset_command
    app.state.wrapper_api_key = wrapper_api_key
    app.state.has_chatted = False
    app.state.tg_lock = asyncio.Lock()

    try:
        yield
    finally:
        await client.disconnect()


app = FastAPI(title="Instinct Telegram OpenAI Bridge", lifespan=lifespan)


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: Union[str, list[Any], None] = ""


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = "instinct"
    messages: list[ChatMessage]
    stream: bool = False


def _extract_text_from_content(content: Any) -> str:
    """Extract plain text from string or OpenAI multipart list content."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    parts.append(text)
            elif isinstance(item, dict) and item.get("type") == "text":
                text = str(item.get("text", "")).strip()
                if text:
                    parts.append(text)
        return "\n".join(parts).strip()
    return ""


def extract_prompt(messages: list[ChatMessage]) -> str:
    """Extract a plain text prompt from the last message in OpenAI format."""
    if not messages:
        raise HTTPException(status_code=400, detail="messages list cannot be empty")

    prompt = _extract_text_from_content(messages[-1].content)
    if not prompt:
        raise HTTPException(
            status_code=400, detail="Last message contains no text prompt"
        )

    return prompt


def extract_project_path(messages: list[ChatMessage]) -> Path | None:
    """Extract the active OpenCode workspace directory from system/developer messages."""
    pattern = re.compile(
        r"(?:Working directory|Current working directory|Workspace|Directory)\s*:\s*([A-Za-z]:\\[^\r\n<>\"']+|/[^\r\n<>\"']+)",
        re.IGNORECASE,
    )
    for msg in messages:
        if msg.role not in ("system", "developer"):
            continue
        text = _extract_text_from_content(msg.content)
        if not text:
            continue
        match = pattern.search(text)
        if not match:
            continue
        raw_path = match.group(1).strip().rstrip(".,;)")
        try:
            candidate = Path(raw_path).resolve()
            if candidate.exists() and candidate.is_dir():
                return candidate
        except (OSError, ValueError):
            continue
    return None


def extract_project_context(messages: list[ChatMessage]) -> str | None:
    """Extract active project workspace summary from system/developer messages."""
    project_path = extract_project_path(messages)
    if project_path is None:
        return None

    tree_lines: list[str] = []
    try:
        entries = sorted(
            (e for e in project_path.iterdir() if e.name not in IGNORED_DIRS),
            key=lambda p: (not p.is_dir(), p.name.lower()),
        )[:30]
        for entry in entries:
            if entry.is_dir():
                try:
                    children = sorted(
                        (c.name for c in entry.iterdir() if c.name not in IGNORED_DIRS),
                        key=str.lower,
                    )[:5]
                    suffix = f" ({', '.join(children)})" if children else ""
                except OSError:
                    suffix = ""
                tree_lines.append(f"- {entry.name}/{suffix}")
            else:
                tree_lines.append(f"- {entry.name}")
    except OSError:
        return None

    sections = [
        "[OpenCode Project Context]",
        f"Project Name: {project_path.name}",
        f"Workspace Path: {project_path}",
    ]
    if tree_lines:
        sections.append("Files:\n" + "\n".join(tree_lines))

    readme_path = project_path / "README.md"
    if readme_path.is_file():
        try:
            readme_text = readme_path.read_text(encoding="utf-8", errors="replace")[:1000].strip()
            if readme_text:
                sections.append(f"README.md:\n{readme_text}")
        except OSError:
            pass

    for manifest_name in ("package.json", "pyproject.toml", "requirements.txt"):
        manifest_path = project_path / manifest_name
        if manifest_path.is_file():
            try:
                manifest_text = manifest_path.read_text(
                    encoding="utf-8", errors="replace"
                )[:500].strip()
                if manifest_text:
                    sections.append(f"{manifest_name}:\n{manifest_text}")
                break
            except OSError:
                pass

    return "\n\n".join(sections)


def parse_review_command(prompt: str) -> tuple[bool, str]:
    """Detect /review or !review commands and extract optional focus notes."""
    match = re.match(r"^[/!]review(?:\s+(.*))?$", prompt.strip(), re.IGNORECASE | re.DOTALL)
    if not match:
        return (False, "")
    return (True, (match.group(1) or "").strip())


def parse_last_command(prompt: str) -> bool:
    """Detect /last or !last commands to fetch the latest bot turn."""
    return bool(re.match(r"^[/!]last$", prompt.strip(), re.IGNORECASE))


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


def _is_sensitive_file(filename: str) -> bool:
    """Return True if a file may contain secrets, keys, or session state."""
    lower = filename.lower()
    if lower in {".env.example", ".env.sample", ".env.template"}:
        return False
    if lower in SENSITIVE_EXACT_NAMES or lower.startswith(".env."):
        return True
    return Path(lower).suffix in SENSITIVE_SUFFIXES


def create_project_zip(project_path: Path) -> tuple[io.BytesIO, int, list[str]]:
    """Zip the project directory while excluding sensitive, ignored, and binary files."""
    project_path = project_path.resolve()
    buf = io.BytesIO()
    file_count = 0
    total_bytes = 0
    skipped_sensitive: list[str] = []

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, dirnames, filenames in os.walk(project_path):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
            root_path = Path(root)
            for fname in sorted(filenames):
                full_path = root_path / fname
                rel_path = full_path.relative_to(project_path)
                if _is_sensitive_file(fname):
                    skipped_sensitive.append(rel_path.as_posix())
                    continue
                if Path(fname).suffix.lower() in SKIP_BINARY_SUFFIXES:
                    continue
                try:
                    file_size = full_path.stat().st_size
                except OSError:
                    continue
                if (
                    file_size > MAX_ZIP_FILE_BYTES
                    or total_bytes + file_size > MAX_ZIP_TOTAL_BYTES
                ):
                    continue
                try:
                    zf.write(full_path, arcname=rel_path.as_posix())
                    total_bytes += file_size
                    file_count += 1
                except OSError:
                    continue

    buf.seek(0)
    buf.name = f"{project_path.name}.zip"
    return buf, file_count, skipped_sensitive


def maybe_local_title_reply(prompt: str) -> str | None:
    """Intercept OpenCode's background title-generation prompts locally."""
    if (
        "Reply with only the title." in prompt
        or "Here is the first message of the conversation:" in prompt
    ):
        match = re.search(r"<message>(.*?)</message>", prompt, re.DOTALL)
        raw = match.group(1) if match else ""
        cleaned = " ".join(raw.split()).strip()
        if not cleaned:
            return "New Chat"
        return cleaned[:40].rstrip()
    return None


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


async def format_bot_messages(client: TelegramClient, messages: list[Any]) -> str:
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


def verify_api_key(request: Request) -> None:
    """Enforce Bearer token auth when WRAPPER_API_KEY is configured."""
    api_key = getattr(request.app.state, "wrapper_api_key", None)
    if api_key is None:
        api_key = os.getenv("WRAPPER_API_KEY", "").strip()
    if not api_key:
        return

    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")

    token = auth[7:].strip()
    if not secrets.compare_digest(token, api_key):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


def is_new_conversation(messages: list[ChatMessage]) -> bool:
    """Return True if the request represents the first user turn in a chat."""
    return len([m for m in messages if m.role == "user"]) == 1


async def send_prompt_to_bot(
    target: Any, prompt: str, entity: str | None = None
) -> Any:
    """Send prompt as text, or as prompt.txt / chunked text when exceeding Telegram's limit."""
    async def _send_msg(text: str) -> Any:
        if entity is not None:
            return await target.send_message(entity, text)
        return await target.send_message(text)

    async def _send_doc(buf: io.BytesIO, caption: str) -> Any:
        if entity is not None:
            return await target.send_file(entity, buf, caption=caption)
        return await target.send_file(buf, caption=caption)

    if len(prompt) <= MAX_TELEGRAM_TEXT:
        return await _send_msg(prompt)

    buf = io.BytesIO(prompt.encode("utf-8"))
    buf.name = "prompt.txt"
    try:
        return await _send_doc(
            buf,
            caption="Please read the attached prompt.txt and respond to it.",
        )
    except Exception:
        chunks = [
            prompt[i : i + MAX_TELEGRAM_TEXT]
            for i in range(0, len(prompt), MAX_TELEGRAM_TEXT)
        ]
        last_sent = None
        for chunk in chunks:
            last_sent = await _send_msg(chunk)
        return last_sent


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


def _sse_chunk(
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


async def _send_to_bot(
    client: TelegramClient,
    bot_username: str,
    prompt: str,
    messages: list[ChatMessage],
    state: Any,
    zip_file: io.BytesIO | None = None,
    zip_caption: str = "",
) -> Any:
    """Optionally reset bot context on new chats and send the user's prompt or zip."""
    bot_reset_command = getattr(state, "bot_reset_command", "")
    new_chat = is_new_conversation(messages)
    reset_sent = False
    if bot_reset_command and new_chat:
        await client.send_message(bot_username, bot_reset_command)
        reset_sent = True
        await asyncio.sleep(1.0)

    if zip_file is not None:
        print(
            f"[instinct-wrapper] Sending review zip {zip_file.name} (new_chat={new_chat}, reset_sent={reset_sent})"
        )
        zip_file.seek(0)
        sent = await client.send_file(bot_username, zip_file, caption=zip_caption)
    else:
        print(
            f"[instinct-wrapper] Sending prompt (new_chat={new_chat}, reset_sent={reset_sent}, chars={len(prompt)})"
        )
        sent = await send_prompt_to_bot(client, prompt, entity=bot_username)

    state.has_chatted = True
    return sent


@app.get("/health")
async def health() -> dict[str, str]:
    """Return unauthenticated liveness status."""
    return {"status": "ok"}


@app.get("/v1/models", dependencies=[Depends(verify_api_key)])
async def list_models() -> dict[str, Any]:
    """Return the OpenAI-compatible model listing."""
    return {
        "object": "list",
        "data": [
            {
                "id": "instinct",
                "object": "model",
                "created": 1700000000,
                "owned_by": "instinct-telegram",
            }
        ],
    }


@app.post("/v1/chat/completions", dependencies=[Depends(verify_api_key)])
async def chat_completions(req: ChatCompletionRequest, request: Request) -> Any:
    """Forward the prompt to the Telegram bot and return OpenAI-compatible output."""
    prompt = extract_prompt(req.messages)
    local_reply = maybe_local_title_reply(prompt)
    review_zip: io.BytesIO | None = None
    review_caption = ""
    is_review = False
    is_last = False

    if local_reply is None:
        is_last = parse_last_command(prompt)
        if not is_last:
            is_review, review_notes = parse_review_command(prompt)
            if is_review:
                project_path = extract_project_path(req.messages)
                if project_path is None:
                    local_reply = "Could not detect the active OpenCode project directory to zip."
                else:
                    review_zip, file_count, skipped_sensitive = create_project_zip(
                        project_path
                    )
                    review_caption = (
                        f"Please review this project ({project_path.name}, {file_count} files) "
                        "file by file: architecture, bugs, security issues, and maintainability. "
                        "Sensitive files (like .env) were automatically excluded."
                    )
                    if review_notes:
                        review_caption += f"\n\nFocus / Notes: {review_notes}"
                    print(
                        f"[instinct-wrapper] Prepared review zip: {review_zip.name} "
                        f"(files={file_count}, skipped_sensitive={len(skipped_sensitive)})"
                    )
            elif is_new_conversation(req.messages):
                project_ctx = extract_project_context(req.messages)
                if project_ctx:
                    prompt = f"{project_ctx}\n\n[User Message]\n{prompt}"
                    print("[instinct-wrapper] Attached local OpenCode project context")
                else:
                    print(
                        "[instinct-wrapper] No local OpenCode project path found in system messages"
                    )

    wait_timeout = 600 if is_review else 180
    max_polls = 90 if is_review else 60
    normal_stable_ticks = 6 if is_review else 5
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created_ts = int(time.time())
    model_name = req.model or "instinct"

    if req.stream:
        if local_reply is not None:
            async def local_stream() -> AsyncGenerator[str, None]:
                yield _sse_chunk(
                    completion_id,
                    created_ts,
                    model_name,
                    {"role": "assistant", "content": local_reply},
                )
                yield _sse_chunk(
                    completion_id,
                    created_ts,
                    model_name,
                    {},
                    finish_reason="stop",
                )
                yield "data: [DONE]\n\n"

            return StreamingResponse(
                local_stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
            )

        client: TelegramClient = request.app.state.tg_client
        bot_username: str = request.app.state.bot_username
        tg_lock: asyncio.Lock = request.app.state.tg_lock

        async def live_stream() -> AsyncGenerator[str, None]:
            yield _sse_chunk(
                completion_id, created_ts, model_name, {"role": "assistant"}
            )
            emitted_text = ""

            async with tg_lock:
                if is_last:
                    recent = await client.get_messages(bot_username, limit=25)
                    latest = extract_latest_bot_turn(recent)
                    full_reply = (
                        await format_bot_messages(client, latest) if latest else ""
                    )
                    if not full_reply:
                        full_reply = "No recent bot replies found."
                    print(
                        f"[instinct-wrapper] Fetched !last turn: messages={len(latest)}, chars={len(full_reply)}"
                    )
                    yield _sse_chunk(
                        completion_id,
                        created_ts,
                        model_name,
                        {"content": full_reply},
                    )
                else:
                    sent = await _send_to_bot(
                        client,
                        bot_username,
                        prompt,
                        req.messages,
                        request.app.state,
                        zip_file=review_zip,
                        zip_caption=review_caption,
                    )

                    deadline = time.monotonic() + wait_timeout
                    last_keepalive = time.monotonic()
                    msgs: list[Any] = []

                    while time.monotonic() < deadline:
                        msgs = await client.get_messages(
                            bot_username, min_id=sent.id, limit=25
                        )
                        if bot_messages_signature(msgs):
                            break
                        if time.monotonic() - last_keepalive >= 10.0:
                            yield ": keepalive\n\n"
                            last_keepalive = time.monotonic()
                        await asyncio.sleep(2.0)

                    if not bot_messages_signature(msgs):
                        yield _sse_chunk(
                            completion_id,
                            created_ts,
                            model_name,
                            {"content": "[Timed out waiting for bot response]"},
                        )
                    else:
                        prev_sig = bot_messages_signature(msgs)
                        current_sig = prev_sig
                        stable_ticks = 0

                        delta, emitted_text = compute_stream_delta(
                            emitted_text, collect_text_only(msgs)
                        )
                        if delta:
                            yield _sse_chunk(
                                completion_id,
                                created_ts,
                                model_name,
                                {"content": delta},
                            )
                            last_keepalive = time.monotonic()

                        for _ in range(max_polls):
                            await asyncio.sleep(1.5)
                            msgs = await client.get_messages(
                                bot_username, min_id=sent.id, limit=25
                            )
                            current_sig = bot_messages_signature(msgs)

                            delta, emitted_text = compute_stream_delta(
                                emitted_text, collect_text_only(msgs)
                            )
                            if delta:
                                yield _sse_chunk(
                                    completion_id,
                                    created_ts,
                                    model_name,
                                    {"content": delta},
                                )
                                last_keepalive = time.monotonic()
                            elif time.monotonic() - last_keepalive >= 10.0:
                                yield ": keepalive\n\n"
                                last_keepalive = time.monotonic()

                            required_stable = (
                                12
                                if (current_sig and _looks_in_progress(current_sig[-1][1]))
                                else normal_stable_ticks
                            )
                            if current_sig == prev_sig and len(current_sig) > 0:
                                stable_ticks += 1
                                if stable_ticks >= required_stable:
                                    break
                            else:
                                prev_sig = current_sig
                                stable_ticks = 0

                        full_reply = await format_bot_messages(client, msgs)
                        print(
                            f"[instinct-wrapper] Collected stream reply: messages={len(current_sig)}, chars={len(full_reply)}"
                        )
                        if full_reply.startswith(emitted_text):
                            remainder = full_reply[len(emitted_text) :]
                            if remainder:
                                yield _sse_chunk(
                                    completion_id,
                                    created_ts,
                                    model_name,
                                    {"content": remainder},
                                )
                        elif full_reply != emitted_text and full_reply:
                            prefix = "\n\n" if emitted_text else ""
                            yield _sse_chunk(
                                completion_id,
                                created_ts,
                                model_name,
                                {"content": f"{prefix}{full_reply}"},
                            )

            yield _sse_chunk(
                completion_id, created_ts, model_name, {}, finish_reason="stop"
            )
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            live_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    if local_reply is not None:
        reply_text = local_reply
    else:
        client = request.app.state.tg_client
        bot_username = request.app.state.bot_username
        tg_lock = request.app.state.tg_lock

        async with tg_lock:
            if is_last:
                recent = await client.get_messages(bot_username, limit=25)
                latest = extract_latest_bot_turn(recent)
                reply_text = (
                    await format_bot_messages(client, latest) if latest else ""
                )
                if not reply_text:
                    reply_text = "No recent bot replies found."
                print(
                    f"[instinct-wrapper] Fetched !last turn (non-stream): messages={len(latest)}, chars={len(reply_text)}"
                )
            else:
                sent = await _send_to_bot(
                    client,
                    bot_username,
                    prompt,
                    req.messages,
                    request.app.state,
                    zip_file=review_zip,
                    zip_caption=review_caption,
                )

                deadline = time.monotonic() + wait_timeout
                msgs = []
                while time.monotonic() < deadline:
                    msgs = await client.get_messages(
                        bot_username, min_id=sent.id, limit=25
                    )
                    if bot_messages_signature(msgs):
                        break
                    await asyncio.sleep(2.0)

                if not bot_messages_signature(msgs):
                    raise HTTPException(
                        status_code=504, detail="Timed out waiting for bot response"
                    )

                prev_sig = bot_messages_signature(msgs)
                stable_ticks = 0

                for _ in range(max_polls):
                    await asyncio.sleep(1.5)
                    msgs = await client.get_messages(
                        bot_username, min_id=sent.id, limit=25
                    )
                    current_sig = bot_messages_signature(msgs)
                    required_stable = (
                        12
                        if (current_sig and _looks_in_progress(current_sig[-1][1]))
                        else normal_stable_ticks
                    )
                    if current_sig == prev_sig and len(current_sig) > 0:
                        stable_ticks += 1
                        if stable_ticks >= required_stable:
                            break
                    else:
                        prev_sig = current_sig
                        stable_ticks = 0

                reply_text = await format_bot_messages(client, msgs)
                print(
                    f"[instinct-wrapper] Collected non-stream reply: messages={len(prev_sig)}, chars={len(reply_text)}"
                )

    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created_ts,
        "model": model_name,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": reply_text},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        },
    }


if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
