"""FastAPI OpenAI-compatible bridge between OpenCode and a Telegram AI bot."""

import asyncio
import io
import os
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Union

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from telethon import TelegramClient
from telethon.sessions import StringSession

from wrapper.commands import (
    build_diff_prompt,
    build_file_prompt,
    create_project_zip,
    handle_pdf_command,
    maybe_local_title_reply,
    parse_diff_command,
    parse_file_command,
    parse_last_command,
    parse_pdf_command,
    parse_review_command,
)
from wrapper.config import (
    BASE_DIR,
    DOWNLOADS_DIR,
    _load_telegram_config,
    load_bots_map,
    parse_bots_config,
)
from wrapper.context import (
    extract_project_context,
    extract_project_path,
    extract_prompt,
    is_new_conversation,
)
from wrapper.formatting import (
    _looks_in_progress,
    bot_messages_signature,
    collect_text_only,
    compute_stream_delta,
    extract_latest_bot_turn,
    extract_pdf_text,
    format_bot_messages,
    is_text_file,
    sse_chunk,
)
from wrapper.models import ChatCompletionRequest, ChatMessage
from wrapper.telegram_bridge import (
    collect_bot_reply_full,
    send_prompt_to_bot,
    send_to_bot,
    stream_bot_reply,
    with_telegram_retry,
)

__all__ = [
    "app",
    "_load_telegram_config",
    "parse_bots_config",
    "load_bots_map",
    "extract_pdf_text",
    "ChatMessage",
    "ChatCompletionRequest",
    "verify_api_key",
    "extract_prompt",
    "extract_project_path",
    "extract_project_context",
    "maybe_local_title_reply",
    "parse_review_command",
    "parse_last_command",
    "parse_file_command",
    "parse_diff_command",
    "parse_pdf_command",
    "handle_pdf_command",
    "build_file_prompt",
    "build_diff_prompt",
    "create_project_zip",
    "is_new_conversation",
    "is_text_file",
    "_looks_in_progress",
    "bot_messages_signature",
    "collect_text_only",
    "compute_stream_delta",
    "extract_latest_bot_turn",
    "format_bot_messages",
    "send_prompt_to_bot",
    "with_telegram_retry",
    "stream_bot_reply",
]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Start Telethon client on startup and disconnect cleanly on shutdown."""
    api_id, api_hash, default_bot = _load_telegram_config()
    bots_map = load_bots_map()
    default_model = next(iter(bots_map.keys()))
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

    bot_entities: dict[str, Any] = {}
    for model_id, username in bots_map.items():
        try:
            bot_entities[model_id] = await client.get_input_entity(username)
        except Exception:
            bot_entities[model_id] = username

    app.state.tg_client = client
    app.state.bots_map = bots_map
    app.state.bot_entities = bot_entities
    app.state.default_model = default_model
    app.state.bot_username = default_bot
    app.state.bot_entity = bot_entities[default_model]
    app.state.bot_reset_command = bot_reset_command
    app.state.wrapper_api_key = wrapper_api_key
    app.state.has_chatted = False
    app.state.tg_lock = asyncio.Lock()

    try:
        yield
    finally:
        await client.disconnect()


app = FastAPI(title="OpenCode Telegram API Wrapper", lifespan=lifespan)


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


@app.get("/health")
async def health() -> dict[str, str]:
    """Return unauthenticated liveness status."""
    return {"status": "ok"}


def _resolve_model_target(requested_model: str, state: Any) -> tuple[str, Any]:
    """Resolve an OpenAI model ID to its configured Telegram bot target."""
    bots_map: dict[str, str] = getattr(state, "bots_map", None) or {}
    bot_entities: dict[str, Any] = getattr(state, "bot_entities", None) or {}
    default_model: str = getattr(state, "default_model", "instinct")

    candidates = [requested_model]
    if "/" in requested_model:
        candidates.append(requested_model.split("/")[-1])

    for cand in candidates:
        if cand in bots_map:
            return (cand, bot_entities.get(cand, bots_map[cand]))

    fallback_target = bot_entities.get(
        default_model,
        getattr(state, "bot_entity", getattr(state, "bot_username", "@instinct_telegram_bot")),
    )
    return (default_model, fallback_target)


@app.get("/v1/models", dependencies=[Depends(verify_api_key)])
async def list_models(request: Request) -> dict[str, Any]:
    """Return the OpenAI-compatible model listing for all configured bots."""
    bots_map: dict[str, str] = getattr(request.app.state, "bots_map", None) or {
        "instinct": getattr(
            request.app.state, "bot_username", "@instinct_telegram_bot"
        )
    }
    return {
        "object": "list",
        "data": [
            {
                "id": model_id,
                "object": "model",
                "created": 1700000000,
                "owned_by": f"telegram:{username}",
            }
            for model_id, username in bots_map.items()
        ],
    }


def _resolve_command(
    prompt: str, messages: list[ChatMessage]
) -> tuple[str, str | None, io.BytesIO | None, str, bool, bool]:
    """Resolve special commands (!last, !review, !file, !diff) and project context.

    Returns (final_prompt, local_reply, review_zip, review_caption, is_review, is_last).
    """
    local_reply = maybe_local_title_reply(prompt)
    if local_reply is not None:
        return (prompt, local_reply, None, "", False, False)

    if parse_last_command(prompt):
        return (prompt, None, None, "", False, True)

    is_pdf, pdf_args = parse_pdf_command(prompt)
    if is_pdf:
        return (
            prompt,
            handle_pdf_command(DOWNLOADS_DIR, pdf_args),
            None,
            "",
            False,
            False,
        )

    is_review, review_notes = parse_review_command(prompt)
    if is_review:
        project_path = extract_project_path(messages)
        if project_path is None:
            return (
                prompt,
                "Could not detect the active OpenCode project directory to zip.",
                None,
                "",
                False,
                False,
            )
        review_zip, file_count, skipped_sensitive = create_project_zip(project_path)
        review_caption = (
            f"Please review this project ({project_path.name}, {file_count} files) "
            "file by file: architecture, bugs, security issues, and maintainability. "
            "Sensitive files (like .env) were automatically excluded. "
            "Format your reply using clean Markdown (headings, bullet points, and code blocks)."
        )
        if review_notes:
            review_caption += f"\n\nFocus / Notes: {review_notes}"
        print(
            f"[instinct-wrapper] Prepared review zip: {review_zip.name} "
            f"(files={file_count}, skipped_sensitive={len(skipped_sensitive)})"
        )
        return (prompt, None, review_zip, review_caption, True, False)

    is_file, file_args = parse_file_command(prompt)
    if is_file:
        project_path = extract_project_path(messages)
        if project_path is None:
            return (
                prompt,
                "Could not detect the active OpenCode project directory for `!file`.",
                None,
                "",
                False,
                False,
            )
        file_prompt, error = build_file_prompt(project_path, file_args)
        if error is not None or file_prompt is None:
            return (prompt, error or "Invalid `!file` command.", None, "", False, False)
        print(f"[instinct-wrapper] Prepared !file prompt (chars={len(file_prompt)})")
        return (file_prompt, None, None, "", False, False)

    is_diff, diff_notes = parse_diff_command(prompt)
    if is_diff:
        project_path = extract_project_path(messages)
        if project_path is None:
            return (
                prompt,
                "Could not detect the active OpenCode project directory for `!diff`.",
                None,
                "",
                False,
                False,
            )
        diff_prompt, error = build_diff_prompt(project_path, diff_notes)
        if error is not None or diff_prompt is None:
            return (prompt, error or "No Git diff available.", None, "", False, False)
        print(f"[instinct-wrapper] Prepared !diff prompt (chars={len(diff_prompt)})")
        return (diff_prompt, None, None, "", False, False)

    if is_new_conversation(messages):
        project_ctx = extract_project_context(messages)
        if project_ctx:
            prompt = f"{project_ctx}\n\n[User Message]\n{prompt}"
            print("[instinct-wrapper] Attached local OpenCode project context")
        else:
            print(
                "[instinct-wrapper] No local OpenCode project path found in system messages"
            )

    return (prompt, None, None, "", False, False)


@app.post("/v1/chat/completions", dependencies=[Depends(verify_api_key)])
async def chat_completions(req: ChatCompletionRequest, request: Request) -> Any:
    """Forward the prompt to the Telegram bot and return OpenAI-compatible output."""
    raw_prompt = extract_prompt(req.messages)
    prompt, local_reply, review_zip, review_caption, is_review, is_last = (
        _resolve_command(raw_prompt, req.messages)
    )

    wait_timeout = 600.0 if is_review else 180.0
    quiet_seconds = 5.0 if is_review else 3.5
    in_progress_quiet_seconds = 18.0 if is_review else 15.0
    max_total_seconds = 180.0 if is_review else 120.0

    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created_ts = int(time.time())
    model_name, resolved_bot_target = _resolve_model_target(
        req.model or "instinct", request.app.state
    )

    if req.stream:
        if local_reply is not None:
            async def local_stream() -> AsyncGenerator[str, None]:
                yield sse_chunk(
                    completion_id,
                    created_ts,
                    model_name,
                    {"role": "assistant", "content": local_reply},
                )
                yield sse_chunk(
                    completion_id, created_ts, model_name, {}, finish_reason="stop"
                )
                yield "data: [DONE]\n\n"

            return StreamingResponse(
                local_stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
            )

        client: TelegramClient = request.app.state.tg_client
        bot_target = resolved_bot_target
        tg_lock: asyncio.Lock = request.app.state.tg_lock

        async def live_stream() -> AsyncGenerator[str, None]:
            yield sse_chunk(
                completion_id, created_ts, model_name, {"role": "assistant"}
            )

            async with tg_lock:
                if is_last:
                    recent = await with_telegram_retry(
                        client, lambda: client.get_messages(bot_target, limit=25)
                    )
                    latest = extract_latest_bot_turn(recent or [])
                    full_reply = (
                        await format_bot_messages(client, latest) if latest else ""
                    )
                    if not full_reply:
                        full_reply = "No recent bot replies found."
                    print(
                        f"[instinct-wrapper] Fetched !last turn: messages={len(latest)}, chars={len(full_reply)}"
                    )
                    yield sse_chunk(
                        completion_id,
                        created_ts,
                        model_name,
                        {"content": full_reply},
                    )
                else:
                    sent = await send_to_bot(
                        client,
                        bot_target,
                        prompt,
                        req.messages,
                        request.app.state,
                        zip_file=review_zip,
                        zip_caption=review_caption,
                    )
                    async for event in stream_bot_reply(
                        client,
                        bot_target,
                        sent.id,
                        wait_timeout=wait_timeout,
                        quiet_seconds=quiet_seconds,
                        in_progress_quiet_seconds=in_progress_quiet_seconds,
                        max_total_seconds=max_total_seconds,
                    ):
                        etype = event["type"]
                        if etype == "delta":
                            yield sse_chunk(
                                completion_id,
                                created_ts,
                                model_name,
                                {"content": event["content"]},
                            )
                        elif etype == "keepalive":
                            yield ": keepalive\n\n"
                        elif etype == "timeout":
                            yield sse_chunk(
                                completion_id,
                                created_ts,
                                model_name,
                                {"content": "[Timed out waiting for bot response]"},
                            )
                        elif etype == "done":
                            print(
                                f"[instinct-wrapper] Collected stream reply: "
                                f"messages={event['message_count']}, chars={event['total_chars']}"
                            )

            yield sse_chunk(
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
        bot_target = resolved_bot_target
        tg_lock = request.app.state.tg_lock

        async with tg_lock:
            if is_last:
                recent = await with_telegram_retry(
                    client, lambda: client.get_messages(bot_target, limit=25)
                )
                latest = extract_latest_bot_turn(recent or [])
                reply_text = (
                    await format_bot_messages(client, latest) if latest else ""
                )
                if not reply_text:
                    reply_text = "No recent bot replies found."
                print(
                    f"[instinct-wrapper] Fetched !last turn (non-stream): messages={len(latest)}, chars={len(reply_text)}"
                )
            else:
                sent = await send_to_bot(
                    client,
                    bot_target,
                    prompt,
                    req.messages,
                    request.app.state,
                    zip_file=review_zip,
                    zip_caption=review_caption,
                )
                reply_text, timed_out, message_count = await collect_bot_reply_full(
                    client,
                    bot_target,
                    sent.id,
                    wait_timeout=wait_timeout,
                    quiet_seconds=quiet_seconds,
                    in_progress_quiet_seconds=in_progress_quiet_seconds,
                    max_total_seconds=max_total_seconds,
                )
                if timed_out:
                    raise HTTPException(
                        status_code=504, detail="Timed out waiting for bot response"
                    )
                print(
                    f"[instinct-wrapper] Collected non-stream reply: messages={message_count}, chars={len(reply_text)}"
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
