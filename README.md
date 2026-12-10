# OpenCode Telegram API Wrapper

A local and cloud-ready **OpenAI-compatible FastAPI bridge** that connects **OpenCode** (CLI, Web, or Desktop) to any **Telegram AI Bot** (such as Instinct) using a **Telethon** userbot session.

```text
OpenCode  ──(HTTP / OpenAI v1 API)──▶  FastAPI (server.py)  ──(Telethon MTProto)──▶  Telegram Bot
```

---

## Key Features

- **OpenAI-Compatible Endpoints:**
  - `GET /v1/models` — exposes the `instinct` model.
  - `POST /v1/chat/completions` — supports both `stream: true` (Server-Sent Events) and `stream: false`.
  - `GET /health` — unauthenticated healthcheck endpoint.
- **True Live Streaming & Keep-Alive Heartbeats:**
  - Streams incremental bot edits/replies in real time while suppressing temporary progress indicators (e.g., `"Thinking..."`, `"جاري..."`).
  - Sends `: keepalive` SSE comments every 10 seconds during long-running tasks so OpenCode never drops the connection prematurely.
- **Automatic Project Context Injection:**
  - On the first message of a new chat, extracts the active workspace directory from OpenCode's system prompt and sends a concise file tree plus `README.md` and manifest (`package.json`, `pyproject.toml`, `requirements.txt`) snippets to the bot.
- **One-Command Project Code Review (`!review`):**
  - Zips the active OpenCode workspace in memory (automatically excluding secrets and heavy folders like `.env`, `*.session`, `*.key`, `.git`, `node_modules`, `.venv`) and uploads it to the bot for a full file-by-file review.
- **Pull Latest Bot Reply (`!last`):**
  - Fetches the latest bot turn (including multi-message replies and generated PDF/code attachments) into OpenCode without re-running the prompt.
- **Attachment & Long-Prompt Handling:**
  - Automatically downloads bot attachments to `downloads/` and inlines text/code files directly in the OpenCode response.
  - Uploads outgoing prompts longer than 4,000 characters as `prompt.txt` (with chunked-text fallback) to avoid Telegram's `MessageTooLongError`.
- **Local Title-Prompt Interception:**
  - Handles OpenCode's background conversation-title requests locally without spamming your Telegram chat.
- **Cloud-Ready Security:**
  - Optional `WRAPPER_API_KEY` Bearer authentication and portable `TELEGRAM_SESSION_STRING` (`StringSession`) with a `Dockerfile` included.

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
```

### 3. First-Time Telegram Login

Run the server once interactively to generate your local `instinct_session.session` file:

```powershell
.\.venv\Scripts\Activate.ps1
uvicorn server:app --host 127.0.0.1 --port 8000
```

When prompted for your phone number, **use full international format** (e.g., `+201000000000`), then enter your Telegram OTP (and 2FA password if enabled).

On subsequent runs on Windows, you can simply double-click **`start.bat`**.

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

Then start OpenCode, run `/models`, and select **Instinct** under **Instinct Telegram Bot**.

> **Tip (Windows Arabic rendering):** Classic PowerShell may render RTL/Arabic text out of order. Run OpenCode inside **Windows Terminal** or open its browser UI via `opencode pair`.

---

## Special Commands (Inside OpenCode Chat)

| Command | Description |
| :--- | :--- |
| `!review` | Zips the active OpenCode project (excluding secrets/dependencies) and sends it to the bot for a full review (10-minute wait timeout). |
| `!review <notes>` | Same as `!review`, with custom focus instructions (e.g., `!review focus on backend security`). |
| `!last` | Pulls the most recent bot reply and downloads any attachments into `downloads/` without re-sending the prompt. |

*(Both `!` and `/` prefixes are supported, though `!review` and `!last` are recommended so OpenCode does not intercept them as internal slash commands.)*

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
   - `WRAPPER_API_KEY` (**strongly recommended** — a strong random secret; update `apiKey` in `opencode.json` to match)
3. **Build and run the container:**
   ```bash
   docker build -t opencode-tg-wrapper .
   docker run -p 8000:8000 --env-file .env opencode-tg-wrapper
   ```

---

## Security Notes

- **Never commit** `.env`, `*.session`, `*.session-journal`, or `downloads/` (all excluded in `.gitignore` and `.dockerignore`).
- **Always set `WRAPPER_API_KEY`** before exposing this service beyond `127.0.0.1`, because anyone who can call the API can send messages from your Telegram account.
- **`!review` Safety Filter:** Automatically skips `.env`, `.env.*` (except `.env.example`/`.env.sample`/`.env.template`), `*.session`, `*.pem`, `*.key`, `credentials.json`, `secrets.json`, `*.sqlite`, `*.db`, `.git/`, `node_modules/`, and `.venv/`.
