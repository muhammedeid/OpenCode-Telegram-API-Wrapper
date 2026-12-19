"""Event-driven, typing-aware Telethon client bridge with FloodWait/reconnect handling."""

import asyncio
import io
import time
from typing import Any, AsyncGenerator, Awaitable, Callable

from telethon import events
from telethon.errors import FloodWaitError

from wrapper.config import MAX_TELEGRAM_TEXT
from wrapper.context import is_new_conversation
from wrapper.formatting import (
    _looks_in_progress,
    collect_text_only,
    compute_stream_delta,
    format_bot_messages,
)
from wrapper.models import ChatMessage


async def with_telegram_retry(
    client: Any,
    coro_factory: Callable[[], Awaitable[Any]],
) -> Any:
    """Reconnect if disconnected and retry once on Telegram FloodWaitError."""
    if hasattr(client, "is_connected") and not client.is_connected():
        if hasattr(client, "connect"):
            await client.connect()

    try:
        return await coro_factory()
    except FloodWaitError as exc:
        wait_seconds = min(getattr(exc, "seconds", 1) + 1, 60)
        print(f"[instinct-wrapper] FloodWaitError: waiting {wait_seconds}s before retry")
        await asyncio.sleep(wait_seconds)
        return await coro_factory()
    except Exception as exc:
        seconds = getattr(exc, "seconds", None)
        if isinstance(seconds, (int, float)) and seconds >= 0:
            wait_seconds = min(seconds + 1, 60)
            print(
                f"[instinct-wrapper] Rate-limited ({type(exc).__name__}): waiting {wait_seconds}s"
            )
            await asyncio.sleep(wait_seconds)
            return await coro_factory()
        raise


async def send_prompt_to_bot(
    target: Any, prompt: str, entity: Any = None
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


async def send_to_bot(
    client: Any,
    bot_target: Any,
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
        await with_telegram_retry(
            client, lambda: client.send_message(bot_target, bot_reset_command)
        )
        reset_sent = True
        await asyncio.sleep(1.0)

    if zip_file is not None:
        print(
            f"[instinct-wrapper] Sending review zip {zip_file.name} (new_chat={new_chat}, reset_sent={reset_sent})"
        )
        zip_file.seek(0)
        sent = await with_telegram_retry(
            client,
            lambda: client.send_file(bot_target, zip_file, caption=zip_caption),
        )
    else:
        print(
            f"[instinct-wrapper] Sending prompt (new_chat={new_chat}, reset_sent={reset_sent}, chars={len(prompt)})"
        )
        sent = await with_telegram_retry(
            client,
            lambda: send_prompt_to_bot(client, prompt, entity=bot_target),
        )

    state.has_chatted = True
    return sent


def _is_typing_event(event: Any) -> bool:
    """Return True if a Telethon UserUpdate event indicates typing/uploading."""
    return bool(
        getattr(event, "typing", False)
        or getattr(event, "uploading", False)
        or getattr(event, "recording", False)
        or getattr(event, "action", None) is not None
    )


async def stream_bot_reply(
    client: Any,
    bot_target: Any,
    sent_id: int,
    *,
    wait_timeout: float = 180.0,
    quiet_seconds: float = 3.5,
    in_progress_quiet_seconds: float = 15.0,
    max_total_seconds: float = 150.0,
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream bot reply events in real time with typing awareness and fallback polling.

    Yields dicts of shape:
      - {"type": "delta", "content": str}
      - {"type": "keepalive"}
      - {"type": "timeout"}
      - {"type": "done", "message_count": int, "total_chars": int}
    """
    msg_map: dict[int, Any] = {}
    activity_event = asyncio.Event()
    last_activity_at = time.monotonic()
    last_typing_at = 0.0
    handlers: list[tuple[Any, Any]] = []

    def _record_message(message: Any) -> None:
        nonlocal last_activity_at
        if not message or getattr(message, "out", False):
            return
        msg_id = getattr(message, "id", 0)
        if msg_id <= sent_id:
            return
        msg_map[msg_id] = message
        last_activity_at = time.monotonic()
        activity_event.set()

    async def _on_new_message(event: Any) -> None:
        _record_message(getattr(event, "message", event))

    async def _on_edited_message(event: Any) -> None:
        _record_message(getattr(event, "message", event))

    async def _on_user_update(event: Any) -> None:
        nonlocal last_typing_at, last_activity_at
        if _is_typing_event(event):
            now = time.monotonic()
            last_typing_at = now
            last_activity_at = now
            activity_event.set()

    use_events = (
        hasattr(client, "add_event_handler") and hasattr(client, "remove_event_handler")
    )
    if use_events:
        handlers = [
            (_on_new_message, events.NewMessage(chats=bot_target, incoming=True)),
            (_on_edited_message, events.MessageEdited(chats=bot_target, incoming=True)),
            (_on_user_update, events.UserUpdate(chats=bot_target)),
        ]
        for fn, builder in handlers:
            client.add_event_handler(fn, builder)

    async def _refresh_from_server() -> None:
        nonlocal last_activity_at
        fetched = await with_telegram_retry(
            client,
            lambda: client.get_messages(bot_target, min_id=sent_id, limit=25),
        )
        changed = False
        for m in fetched or []:
            if not m or getattr(m, "out", False):
                continue
            mid = getattr(m, "id", 0)
            if mid <= sent_id:
                continue
            prev = msg_map.get(mid)
            prev_key = (
                (getattr(prev, "text", None) or "").strip(),
                getattr(prev, "media", None) is not None,
            ) if prev is not None else None
            new_key = (
                (getattr(m, "text", None) or "").strip(),
                getattr(m, "media", None) is not None,
            )
            msg_map[mid] = m
            if new_key != prev_key:
                changed = True
        if changed:
            last_activity_at = time.monotonic()

    try:
        start_time = time.monotonic()
        wait_deadline = start_time + wait_timeout
        last_keepalive = start_time
        last_poll = start_time

        # Phase 1: wait for first bot message (event-driven + safety poll)
        while not msg_map and time.monotonic() < wait_deadline:
            activity_event.clear()
            try:
                await asyncio.wait_for(activity_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass

            now = time.monotonic()
            if not msg_map and (now - last_poll >= 4.0):
                await _refresh_from_server()
                last_poll = now

            if not msg_map and (now - last_keepalive >= 10.0):
                yield {"type": "keepalive"}
                last_keepalive = now

        if not msg_map:
            yield {"type": "timeout"}
            return

        # Phase 2: live streaming until bot stops typing and stays quiet
        emitted_text = ""
        phase2_deadline = time.monotonic() + max_total_seconds
        last_poll = time.monotonic()

        while True:
            ordered = sorted(msg_map.values(), key=lambda m: getattr(m, "id", 0))
            current_text = collect_text_only(ordered)
            delta, emitted_text = compute_stream_delta(emitted_text, current_text)
            if delta:
                yield {"type": "delta", "content": delta}
                last_keepalive = time.monotonic()

            now = time.monotonic()
            if now >= phase2_deadline:
                break

            bot_is_typing = last_typing_at > 0 and (now - last_typing_at) < 6.0
            last_msg_text = (
                (getattr(ordered[-1], "text", None) or "").strip() if ordered else ""
            )
            required_quiet = (
                in_progress_quiet_seconds
                if _looks_in_progress(last_msg_text)
                else quiet_seconds
            )

            if not bot_is_typing and (now - last_activity_at) >= required_quiet:
                break

            if now - last_poll >= 4.0:
                await _refresh_from_server()
                last_poll = now
                continue

            if now - last_keepalive >= 10.0:
                yield {"type": "keepalive"}
                last_keepalive = now

            activity_event.clear()
            try:
                await asyncio.wait_for(activity_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

        # Final reconciliation sweep (catches any missed edits or final attachments)
        await _refresh_from_server()
        final_messages = sorted(msg_map.values(), key=lambda m: getattr(m, "id", 0))
        full_reply = await format_bot_messages(client, final_messages)

        if full_reply.startswith(emitted_text):
            remainder = full_reply[len(emitted_text) :]
            if remainder:
                yield {"type": "delta", "content": remainder}
        elif full_reply != emitted_text and full_reply:
            prefix = "\n\n" if emitted_text else ""
            yield {"type": "delta", "content": f"{prefix}{full_reply}"}

        yield {
            "type": "done",
            "message_count": len(final_messages),
            "total_chars": len(full_reply),
        }
    finally:
        if use_events:
            for fn, builder in handlers:
                client.remove_event_handler(fn, builder)


async def collect_bot_reply_full(
    client: Any,
    bot_target: Any,
    sent_id: int,
    *,
    wait_timeout: float = 180.0,
    quiet_seconds: float = 3.5,
    in_progress_quiet_seconds: float = 15.0,
    max_total_seconds: float = 150.0,
) -> tuple[str, bool, int]:
    """Consume stream_bot_reply into a complete string for non-streaming endpoints.

    Returns (reply_text, timed_out, message_count).
    """
    parts: list[str] = []
    timed_out = False
    message_count = 0

    async for event in stream_bot_reply(
        client,
        bot_target,
        sent_id,
        wait_timeout=wait_timeout,
        quiet_seconds=quiet_seconds,
        in_progress_quiet_seconds=in_progress_quiet_seconds,
        max_total_seconds=max_total_seconds,
    ):
        etype = event["type"]
        if etype == "delta":
            parts.append(event["content"])
        elif etype == "timeout":
            timed_out = True
        elif etype == "done":
            message_count = event["message_count"]

    return ("".join(parts), timed_out, message_count)
