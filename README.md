# OpenCode Telegram API Wrapper

A local and cloud-ready **OpenAI-compatible FastAPI bridge** that connects **OpenCode** (CLI, Web, or Desktop) to any **Telegram AI Bot** (such as Instinct) using a **Telethon** userbot session.

```text
OpenCode  ──(HTTP / OpenAI v1 API)──▶  FastAPI (server.py)  ──(Telethon MTProto)──▶  Telegram Bot
```

---

## Key Features

- **OpenAI-Compatible Endpoints:**
  - `GET /v1/models` — exposes all configured Telegram bots (`instinct` by default, or multiple via `BOTS`).
  - `POST /v1/chat/completions` — supports both `stream: true` (Server-Sent Events) and `stream: false`.
  - `GET /health` — unauthenticated healthcheck endpoint.
- **Multi-Bot Routing:**
  - Configure multiple Telegram bots in `.env` (`BOTS=instinct:@instinct_telegram_bot,helper:@AnotherBot`) and switch between them directly in OpenCode's `/models` menu.
- **Event-Driven, Typing-Aware Streaming:**
  - Uses Telethon `NewMessage`, `MessageEdited`, and `UserUpdate` (typing/uploading) events for near-zero-latency streaming with a safety polling fallback.
  - Suppresses temporary progress indicators (e.g., `"Thinking..."`, `"جاري..."`) and emits `: keepalive` SSE comments every 10 seconds during long tasks.
- **Resilience (`FloodWaitError` & Auto-Reconnect):**
  - Automatically reconnects if the Telegram socket drops and waits/retries once on `FloodWaitError`.
- **Automatic Project Context Injection:**
  - On the first message of a new chat, extracts the active workspace directory from OpenCode's system prompt and sends a concise file tree plus `README.md` and manifest snippets to the bot.
- **Targeted & Full Code Review Commands:**
  - `!file <path1> [path2 ...] [question]` — sends up to 5 specific workspace files (with path-traversal and secret checks) for instant review.
  - `!diff [notes]` — sends current staged & unstaged `git diff` (excluding sensitive files) for fast pre-commit review.
  - `!review [notes]` — zips the active OpenCode workspace in memory (excluding secrets and heavy folders) and uploads it for a full file-by-file review.
  - `!last` — pulls the most recent bot reply and downloads any attachments into `downloads/` without re-running the prompt.
- **Attachment, PDF & Long-Prompt Handling:**
  - Automatically downloads bot attachments to `downloads/` (deduplicating repeated downloads) and returns clean Markdown link cards for PDFs, with on-demand text extraction via `!pdf [pages]` (or automatic inlining via `AUTO_EXTRACT_PDF=true`).
  - Uploads outgoing prompts longer than 4,000 characters as `prompt.txt` (with chunked-text fallback).
- **Local Title-Prompt Interception:**
  - Handles OpenCode's background conversation-title requests locally without spamming your Telegram chat.
- **Modular Architecture & CI:**
  - Cleanly organized under `wrapper/` with automated `pytest` tests and GitHub Actions CI.

---

## Project Structure

```text
.
├── server.py               # FastAPI entrypoint & backwards-compatible exports
├── export_session.py       # Export local .session into TELEGRAM_SESSION_STRING
├── start.bat               # One-click Windows launcher
├── Dockerfile              # Cloud/container deployment image
├── wrapper/
│   ├── config.py           # Constants, .env loader, sensitive-file filter
│   ├── models.py           # Pydantic OpenAI-compatible request schemas
│   ├── context.py          # Prompt & OpenCode workspace context extraction
│   ├── formatting.py       # Delta computation, media download, SSE formatting
│   ├── commands.py         # !review, !file, !diff, !last & title interception
│   └── telegram_bridge.py  # Event-driven typing-aware Telethon bridge & retries
└── tests/
    └── test_wrapper.py     # Unit & API tests (pytest)
```

---

## Prerequisites

- Python **3.10+** (recommended: 3.12 via [`uv`](https://docs.astral.sh/uv/) or `venv`)
- Telegram API credentials (`TELEGRAM_API_ID` & `TELEGRAM_API_HASH`) from [https://my.telegram.org](https://my.telegram.org)
- Target Telegram bot username (e.g. `@instinct_telegram_bot`)
- [OpenCode](https://opencode.ai) CLI / Desktop / Web

---

## Quick Start (Local)

### 1. Clone & Install Dependencies

```powershell
git clone https://github.com/muhammedeid/OpenCode-Telegram-API-Wrapper.git
cd OpenCode-Telegram-API-Wrapper

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

*(Or with `uv`: `uv venv .venv --python 3.12` followed by `uv pip install --python .venv\Scripts\python.exe -r requirements.txt`.)*

### 2. Configure `.env`

Copy `.env.example` to `.env` and fill in your credentials:

```powershell
Copy-Item .env.example .env
```

```env
TELEGRAM_API_ID=12345678
TELEGRAM_API_HASH=your_api_hash_here
BOT_USERNAME=@instinct_telegram_bot

# Optional: route multiple OpenCode model IDs to different Telegram bots
# BOTS=instinct:@instinct_telegram_bot,helper:@AnotherBot
```

### 3. First-Time Telegram Login

Run the server once interactively to generate your local `instinct_session.session` file:

```powershell
.\.venv\Scripts\Activate.ps1
uvicorn server:app --host 127.0.0.1 --port 8000
```

When prompted for your phone number, **use full international format** (e.g., `+201000000000`), then enter your Telegram OTP (and 2FA password if enabled).

On subsequent runs on Windows, simply double-click **`start.bat`**.

---

## Configure OpenCode

Merge the following provider configuration into `~/.config/opencode/opencode.json` (on Windows: `%USERPROFILE%\.config\opencode\opencode.json`):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "instinct-tg": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Instinct Telegram Bot",
      "options": {
        "baseURL": "http://127.0.0.1:8000/v1",
        "apiKey": "dummy-key"
      },
      "models": {
        "instinct": {
          "name": "Instinct"
        }
      }
    }
  }
}
```

*(If you set `BOTS=instinct:@instinct_telegram_bot,helper:@AnotherBot`, add `"helper": { "name": "Helper Bot" }` under `"models"` to switch between them in OpenCode.)*

Then start OpenCode, run `/models`, and select **Instinct** under **Instinct Telegram Bot**.

> **Tip (Windows Arabic rendering):** Classic PowerShell may render RTL/Arabic text out of order. Run OpenCode inside **Windows Terminal** or open its browser UI via `opencode pair`.

---

## Special Commands (Inside OpenCode Chat)

| Command | Description |
| :--- | :--- |
| `!file <path1> [path2 ...] [question]` | Sends up to 5 workspace files (max 100KB each; blocks secrets and path traversal) for quick targeted feedback. |
| `!diff [notes]` | Sends current staged & unstaged `git diff` (excluding `.env`, keys, and sessions) for fast pre-commit review. |
| `!review [notes]` | Zips the active OpenCode project (excluding secrets/dependencies) and sends it to the bot for a full review (10-minute wait timeout). |
| `!last` | Pulls the most recent bot reply and downloads any attachments into `downloads/` without re-sending the prompt. |
| `!pdf [pages]` | Reads text locally from the latest downloaded PDF (e.g. `!pdf` or `!pdf 1-3`) with clean Arabic RTL formatting. |

*(Both `!` and `/` prefixes are supported, though the `!` prefix is recommended so OpenCode does not intercept them as internal slash commands.)*

---

## Running Tests

```powershell
pip install -r requirements-dev.txt
pytest -v
```

---

## Docker & Cloud Deployment

1. **Stop the local server** (so `instinct_session.session` is unlocked) and export a portable `StringSession`:
   ```powershell
   .\.venv\Scripts\python.exe export_session.py
   ```
2. **Set environment variables** on your cloud host:
   - `TELEGRAM_API_ID`
   - `TELEGRAM_API_HASH`
   - `BOT_USERNAME`
   - `TELEGRAM_SESSION_STRING` (output from `export_session.py`)
   - `WRAPPER_API_KEY` (**strongly recommended** — update `apiKey` in `opencode.json` to match)
3. **Build and run the container:**
   ```bash
   docker build -t opencode-tg-wrapper .
   docker run -p 8000:8000 --env-file .env opencode-tg-wrapper
   ```

---

## Security Notes

- **Never commit** `.env`, `*.session`, `*.session-journal`, or `downloads/` (all excluded in `.gitignore` and `.dockerignore`).
- **Always set `WRAPPER_API_KEY`** before exposing this service beyond `127.0.0.1`, because anyone who can call the API can send messages from your Telegram account.
- **Safety Filters:** `!file`, `!diff`, and `!review` automatically block/exclude `.env`, `.env.*` (except `.env.example`/`.env.sample`/`.env.template`), `*.session`, `*.pem`, `*.key`, `credentials.json`, `secrets.json`, `*.sqlite`, `*.db`, `.git/`, `node_modules/`, and `.venv/`.

---

## License

MIT License — see [LICENSE](LICENSE).
