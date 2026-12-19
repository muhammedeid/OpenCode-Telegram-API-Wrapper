"""Automated unit and API tests for OpenCode Telegram API Wrapper."""

import asyncio
import json
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import server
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
from wrapper.config import parse_bots_config
from wrapper.context import extract_project_context, extract_project_path, is_new_conversation
from wrapper.formatting import (
    _fix_visual_rtl_line,
    _looks_in_progress,
    bot_messages_signature,
    compute_stream_delta,
    extract_latest_bot_turn,
    extract_pdf_text,
    format_bot_messages,
    is_text_file,
)
from wrapper.models import ChatMessage
from wrapper.telegram_bridge import (
    send_prompt_to_bot,
    stream_bot_reply,
    with_telegram_retry,
)


def _init_test_app_state(api_key: str = "") -> None:
    server.app.state.wrapper_api_key = api_key
    server.app.state.bot_username = "@test_bot"
    server.app.state.bot_entity = "@test_bot"
    server.app.state.bot_reset_command = ""
    server.app.state.has_chatted = False
    server.app.state.tg_lock = asyncio.Lock()


def test_health_and_api_key_auth():
    client = TestClient(server.app)

    _init_test_app_state(api_key="")
    assert client.get("/health").status_code == 200
    resp = client.get("/v1/models")
    assert resp.status_code == 200
    assert resp.json()["data"][0]["id"] == "instinct"

    _init_test_app_state(api_key="super-secret")
    assert client.get("/health").status_code == 200
    assert client.get("/v1/models").status_code == 401
    assert (
        client.get("/v1/models", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )
    ok = client.get("/v1/models", headers={"Authorization": "Bearer super-secret"})
    assert ok.status_code == 200


def test_local_title_interception_stream_and_non_stream():
    client = TestClient(server.app)
    _init_test_app_state(api_key="")

    title_prompt = (
        "Here is the first message of the conversation:\n\n"
        "<message>\nhello world\n</message>\n\n"
        "Reply with only the title."
    )
    assert maybe_local_title_reply(title_prompt) == "hello world"
    assert maybe_local_title_reply("regular question") is None

    non_stream = client.post(
        "/v1/chat/completions",
        json={
            "model": "instinct",
            "messages": [{"role": "user", "content": title_prompt}],
            "stream": False,
        },
    )
    assert non_stream.status_code == 200
    assert non_stream.json()["choices"][0]["message"]["content"] == "hello world"

    stream = client.post(
        "/v1/chat/completions",
        json={
            "model": "instinct",
            "messages": [{"role": "user", "content": title_prompt}],
            "stream": True,
        },
    )
    assert stream.status_code == 200
    assert "data: [DONE]" in stream.text
    first_data_line = next(
        line for line in stream.text.splitlines() if line.startswith("data: {")
    )
    payload = json.loads(first_data_line[len("data: ") :])
    assert payload["choices"][0]["delta"]["content"] == "hello world"


def test_command_parsers():
    assert parse_review_command("!review focus on auth") == (True, "focus on auth")
    assert parse_review_command("/review") == (True, "")
    assert parse_review_command("hello") == (False, "")

    assert parse_last_command("!last") is True
    assert parse_last_command("/last") is True
    assert parse_last_command("last") is False

    assert parse_file_command("!file src/app.py explain this") == (
        True,
        "src/app.py explain this",
    )
    assert parse_file_command("file src/app.py") == (False, "")

    assert parse_diff_command("!diff check bugs") == (True, "check bugs")
    assert parse_diff_command("/diff") == (True, "")
    assert parse_diff_command("show diff") == (False, "")


def test_build_file_prompt_security_and_multi_file(tmp_path: Path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "a.py").write_text("print('a')\n", encoding="utf-8")
    (src_dir / "b.js").write_text("console.log('b');\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=123\n", encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"\x00\x01\x02")

    prompt, err = build_file_prompt(tmp_path, "src/a.py")
    assert err is None
    assert prompt is not None
    assert "### File: `src/a.py`" in prompt
    assert "print('a')" in prompt

    prompt2, err2 = build_file_prompt(
        tmp_path, "src/a.py src/b.js check how these interact"
    )
    assert err2 is None
    assert prompt2 is not None
    assert "src/a.py" in prompt2 and "src/b.js" in prompt2
    assert "check how these interact" in prompt2

    _, traversal_err = build_file_prompt(tmp_path, "../outside.txt")
    assert traversal_err is not None and "outside" in traversal_err.lower()

    _, env_err = build_file_prompt(tmp_path, ".env")
    assert env_err is not None and "sensitive" in env_err.lower()

    _, missing_err = build_file_prompt(tmp_path, "nope.py")
    assert missing_err is not None and "not found" in missing_err.lower()

    _, bin_err = build_file_prompt(tmp_path, "bin.dat")
    assert bin_err is not None and "binary" in bin_err.lower()


def test_build_diff_prompt_git_states(tmp_path: Path):
    # Non-git folder
    _, non_git_err = build_diff_prompt(tmp_path, "")
    assert non_git_err is not None and "not a git repository" in non_git_err.lower()

    # Initialize git repo
    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(tmp_path),
            check=True,
            capture_output=True,
            text=True,
        )

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test User")
    app_file = tmp_path / "app.py"
    app_file.write_text("x = 1\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-m", "init")

    # Clean repo
    _, clean_err = build_diff_prompt(tmp_path, "")
    assert clean_err is not None and "no uncommitted" in clean_err.lower()

    # Staged + unstaged changes + .env (must be excluded from diff)
    staged_file = tmp_path / "new.py"
    staged_file.write_text("y = 2\n", encoding="utf-8")
    git("add", "new.py")
    app_file.write_text("x = 42\n", encoding="utf-8")
    (tmp_path / ".env").write_text("API_KEY=DO_NOT_LEAK\n", encoding="utf-8")
    git("add", ".env")

    diff_prompt, err = build_diff_prompt(tmp_path, "verify before commit")
    assert err is None
    assert diff_prompt is not None
    assert "### Staged Diff" in diff_prompt
    assert "### Unstaged Diff" in diff_prompt
    assert "x = 42" in diff_prompt
    assert "y = 2" in diff_prompt
    assert "DO_NOT_LEAK" not in diff_prompt
    assert "verify before commit" in diff_prompt


def test_create_project_zip_excludes_secrets(tmp_path: Path):
    (tmp_path / "server.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=abc\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("SECRET=\n", encoding="utf-8")
    (tmp_path / "bot.session").write_bytes(b"session-bytes")
    venv_dir = tmp_path / ".venv"
    venv_dir.mkdir()
    (venv_dir / "ignored.py").write_text("pass\n", encoding="utf-8")

    buf, file_count, skipped = create_project_zip(tmp_path)
    assert buf.name == f"{tmp_path.name}.zip"
    assert file_count == 2
    assert ".env" in skipped
    assert "bot.session" in skipped

    with zipfile.ZipFile(buf, "r") as zf:
        names = set(zf.namelist())
    assert names == {"server.py", ".env.example"}


def test_context_and_formatting_helpers(tmp_path: Path):
    (tmp_path / "README.md").write_text("# Demo Project\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    messages = [
        ChatMessage(
            role="system",
            content=f"Env info\nWorking directory: {tmp_path}\nOS: test",
        ),
        ChatMessage(role="user", content="explain this project"),
    ]
    assert is_new_conversation(messages) is True
    assert extract_project_path(messages) == tmp_path.resolve()
    ctx = extract_project_context(messages)
    assert ctx is not None
    assert tmp_path.name in ctx and "main.py" in ctx and "Demo Project" in ctx

    assert _looks_in_progress("خليني أشوف البروجكت") is True
    assert _looks_in_progress("Done.") is False
    assert compute_stream_delta("", "جاري التفكير...") == ("", "")
    assert compute_stream_delta("", "Hello") == ("Hello", "Hello")
    assert compute_stream_delta("Hello", "Hello world") == (" world", "Hello world")

    assert is_text_file("app.py", b"print(1)") is True
    assert is_text_file("a.bin", b"\x00\x01") is False

    sig = bot_messages_signature(
        [SimpleNamespace(id=1, out=False, text="", media=object())]
    )
    assert sig == ((1, "", True),)

    latest = extract_latest_bot_turn(
        [
            SimpleNamespace(id=10, out=True, text="p1", media=None),
            SimpleNamespace(id=11, out=False, text="r1", media=None),
            SimpleNamespace(id=12, out=True, text="p2", media=None),
            SimpleNamespace(id=14, out=False, text="r2b", media=None),
            SimpleNamespace(id=13, out=False, text="r2a", media=None),
        ]
    )
    assert [m.id for m in latest] == [13, 14]


def test_send_prompt_to_bot_short_and_long():
    calls = []

    class FakeConv:
        async def send_message(self, text):
            calls.append(("msg", len(text)))
            return SimpleNamespace(id=1)

        async def send_file(self, buf, caption=""):
            calls.append(("file", buf.name, len(buf.getvalue())))
            return SimpleNamespace(id=2)

    asyncio.run(send_prompt_to_bot(FakeConv(), "short"))
    asyncio.run(send_prompt_to_bot(FakeConv(), "x" * 4500))
    assert calls == [("msg", 5), ("file", "prompt.txt", 4500)]


def test_with_telegram_retry_reconnect_and_flood_wait():
    class FakeFlood(Exception):
        def __init__(self, seconds: int):
            super().__init__(f"Flood wait {seconds}s")
            self.seconds = seconds

    class FakeClient:
        def __init__(self):
            self.connected = False
            self.connect_calls = 0

        def is_connected(self):
            return self.connected

        async def connect(self):
            self.connect_calls += 1
            self.connected = True

    client = FakeClient()
    attempts = 0

    async def flaky():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FakeFlood(0)
        return "ok"

    result = asyncio.run(with_telegram_retry(client, flaky))
    assert result == "ok"
    assert client.connect_calls == 1
    assert attempts == 2


def test_stream_bot_reply_event_driven_and_typing():
    class FakeEventClient:
        def __init__(self):
            self.handlers = []
            self.server_msgs = []

        def add_event_handler(self, fn, builder):
            self.handlers.append((fn, type(builder).__name__))

        def remove_event_handler(self, fn, builder):
            self.handlers = [(f, b) for f, b in self.handlers if f != fn]

        async def emit(self, builder_name: str, event):
            for fn, bname in list(self.handlers):
                if bname == builder_name:
                    await fn(event)

        async def get_messages(self, target, min_id=0, limit=25):
            return [m for m in self.server_msgs if m.id > min_id]

    async def run():
        client = FakeEventClient()
        events_out = []

        async def producer():
            await asyncio.sleep(0.05)
            m1 = SimpleNamespace(id=11, out=False, text="Hello", media=None, file=None, document=None)
            client.server_msgs = [m1]
            await client.emit("NewMessage", SimpleNamespace(message=m1))
            await asyncio.sleep(0.05)
            # Bot starts typing (extends wait beyond quiet_seconds=0.15)
            await client.emit("UserUpdate", SimpleNamespace(typing=True))
            await asyncio.sleep(0.05)
            m1_edit = SimpleNamespace(id=11, out=False, text="Hello world!", media=None, file=None, document=None)
            client.server_msgs = [m1_edit]
            await client.emit("MessageEdited", SimpleNamespace(message=m1_edit))

        prod_task = asyncio.create_task(producer())
        async for ev in stream_bot_reply(
            client,
            "@bot",
            10,
            wait_timeout=2.0,
            quiet_seconds=0.15,
            in_progress_quiet_seconds=0.5,
            max_total_seconds=2.0,
        ):
            events_out.append(ev)
        await prod_task

        assert client.handlers == []
        deltas = "".join(e["content"] for e in events_out if e["type"] == "delta")
        assert deltas == "Hello world!"
        assert any(e["type"] == "done" and e["message_count"] == 1 for e in events_out)

    asyncio.run(run())


def _write_minimal_pdf(pdf_path: Path, text: str) -> None:
    """Create a valid minimal single-page PDF containing the given ASCII text."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /MediaBox [0 0 612 792] /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
        + stream
        + b"\nendstream\nendobj\n",
    ]
    header = b"%PDF-1.4\n"
    offsets = []
    body = bytearray()
    for obj in objects:
        offsets.append(len(header) + len(body))
        body.extend(obj)
    xref_pos = len(header) + len(body)
    xref = [f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1")]
    for off in offsets:
        xref.append(f"{off:010d} 00000 n \n".encode("latin-1"))
    trailer = (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n"
    ).encode("latin-1")
    pdf_path.write_bytes(header + body + b"".join(xref) + trailer)


def test_parse_bots_config_and_multi_bot_models():
    assert parse_bots_config("", "@default_bot") == {"instinct": "@default_bot"}
    assert parse_bots_config("instinct:@bot1, helper:@bot2") == {
        "instinct": "@bot1",
        "helper": "@bot2",
    }

    try:
        parse_bots_config("", "PUT_YOUR_BOT_HERE")
        raise AssertionError("Expected RuntimeError for placeholder")
    except RuntimeError:
        pass

    try:
        parse_bots_config("invalid_entry_without_colon")
        raise AssertionError("Expected RuntimeError for malformed BOTS")
    except RuntimeError:
        pass

    client = TestClient(server.app)
    _init_test_app_state(api_key="")
    server.app.state.bots_map = {"instinct": "@bot1", "helper": "@bot2"}
    server.app.state.bot_entities = {"instinct": "@bot1", "helper": "@bot2"}
    server.app.state.default_model = "instinct"

    resp = client.get("/v1/models")
    assert resp.status_code == 200
    ids = [item["id"] for item in resp.json()["data"]]
    assert ids == ["instinct", "helper"]

    model_name, target = server._resolve_model_target("instinct-tg/helper", server.app.state)
    assert model_name == "helper"
    assert target == "@bot2"


def test_extract_pdf_text_and_format_bot_messages(tmp_path: Path, monkeypatch):
    pdf_path = tmp_path / "report.pdf"
    _write_minimal_pdf(pdf_path, "Hello PDF Report")

    extracted = extract_pdf_text(pdf_path)
    assert "Hello PDF Report" in extracted
    assert "#### Page 1" in extracted

    class FakeDownloadClient:
        async def download_media(self, message, file=None):
            return str(pdf_path)

    ack_msg = SimpleNamespace(
        id=41,
        out=False,
        text="تمام، رجعت شغال عليه. هرجعلك بالمراجعة لما تخلص.",
        media=None,
        file=None,
        document=None,
    )
    msg = SimpleNamespace(
        id=42, out=False, text="Review complete.", media=object(), file=object(), document=object()
    )

    # Default: clean clickable PDF link card (no raw dump) + transient ack filtered
    monkeypatch.delenv("AUTO_EXTRACT_PDF", raising=False)
    card = asyncio.run(format_bot_messages(FakeDownloadClient(), [ack_msg, msg]))
    assert "رجعت شغال" not in card
    assert "Review complete." in card
    assert "📎 **PDF Attachment (1 page):** [report.pdf](file://" in card
    assert "Hello PDF Report" not in card

    # Opt-in: AUTO_EXTRACT_PDF=true inlines full PDF text
    monkeypatch.setenv("AUTO_EXTRACT_PDF", "true")
    inlined = asyncio.run(format_bot_messages(FakeDownloadClient(), [msg]))
    assert "Review complete." in inlined
    assert "### 📎 PDF: `report.pdf`" in inlined
    assert "Hello PDF Report" in inlined


def test_pdf_command_and_page_ranges(tmp_path: Path):
    assert parse_pdf_command("!pdf") == (True, "")
    assert parse_pdf_command("!pdf 1-3") == (True, "1-3")
    assert parse_pdf_command("/pdf 2") == (True, "2")
    assert parse_pdf_command("pdf 2") == (False, "")

    assert "No downloaded PDF" in handle_pdf_command(tmp_path, "")

    pdf_path = tmp_path / "latest_review.pdf"
    _write_minimal_pdf(pdf_path, "Page One Summary")

    out = handle_pdf_command(tmp_path, "")
    assert "latest_review.pdf" in out
    assert "Page One Summary" in out

    out_p1 = handle_pdf_command(tmp_path, "1")
    assert "Showing pages **1–1**" in out_p1
    assert "Page One Summary" in out_p1

    out_range = handle_pdf_command(tmp_path, "1-1")
    assert "Page One Summary" in out_range

    out_bad = handle_pdf_command(tmp_path, "abc")
    assert "Usage:" in out_bad


def test_fix_visual_rtl_line_preserves_arabic_and_ltr():
    # Visual-order line containing Arabic, ligature 'ﻻ', digits '٢٤', brackets, and Latin 'ﬂ' ligature
    raw = "(n8n work\ufb02ow) \ufefb \ufe94\ufecc\ufea0\ufe8d\ufeae\ufee3 \ufe93\ufea9\ufe8d\ufecb\ufe87 \u0662\u0664"
    fixed = _fix_visual_rtl_line(raw)
    assert "إعادة مراجعة" in fixed
    assert "لا" in fixed
    assert "٢٤" in fixed
    assert "(n8n workflow)" in fixed
