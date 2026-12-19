"""Configuration constants and environment loaders for the wrapper."""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
MAX_INLINE_FILE_BYTES = 200_000
MAX_TELEGRAM_TEXT = 4000
MAX_ZIP_FILE_BYTES = 2 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 15 * 1024 * 1024
MAX_SINGLE_FILE_COMMAND_BYTES = 100_000
MAX_DIFF_CHARS = 40_000
MAX_PDF_EXTRACT_CHARS = 30_000
MAX_PDF_PAGES = 30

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


def parse_bots_config(bots_env: str, fallback_bot_username: str = "") -> dict[str, str]:
    """Parse BOTS CSV ('model:@bot1,model2:@bot2') or fall back to BOT_USERNAME."""
    bots_map: dict[str, str] = {}
    raw_bots = bots_env.strip()

    if raw_bots:
        for entry in raw_bots.split(","):
            item = entry.strip()
            if not item:
                continue
            if ":" not in item:
                raise RuntimeError(
                    f"Invalid BOTS entry '{item}'. Expected format: model_id:@bot_username"
                )
            model_id, username = item.split(":", 1)
            model_id = model_id.strip()
            username = username.strip()
            if not model_id or not username or username.startswith("PUT_YOUR_"):
                raise RuntimeError(
                    f"Invalid BOTS entry '{item}'. Both model_id and @bot_username are required."
                )
            bots_map[model_id] = username

    if not bots_map:
        fallback = fallback_bot_username.strip()
        if not fallback or fallback.startswith("PUT_YOUR_"):
            raise RuntimeError(
                "BOT_USERNAME (or BOTS) is missing or still a placeholder in .env"
            )
        bots_map["instinct"] = fallback

    return bots_map


def load_bots_map() -> dict[str, str]:
    """Load the configured model-id -> Telegram bot username map from env."""
    return parse_bots_config(
        os.getenv("BOTS", ""),
        os.getenv("BOT_USERNAME", ""),
    )


def _load_telegram_config() -> tuple[int, str, str]:
    """Load and validate Telegram API credentials and default target bot username."""
    raw_api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()

    if not raw_api_id or raw_api_id.startswith("PUT_YOUR_"):
        raise RuntimeError(
            "TELEGRAM_API_ID is missing or still a placeholder in .env"
        )
    if not api_hash or api_hash.startswith("PUT_YOUR_"):
        raise RuntimeError(
            "TELEGRAM_API_HASH is missing or still a placeholder in .env"
        )

    try:
        api_id = int(raw_api_id)
    except ValueError as exc:
        raise RuntimeError("TELEGRAM_API_ID must be an integer") from exc

    bots_map = load_bots_map()
    default_bot = next(iter(bots_map.values()))
    return api_id, api_hash, default_bot


def is_sensitive_file(filename: str) -> bool:
    """Return True if a file may contain secrets, keys, or session state."""
    lower = filename.lower()
    if lower in {".env.example", ".env.sample", ".env.template"}:
        return False
    if lower in SENSITIVE_EXACT_NAMES or lower.startswith(".env."):
        return True
    return Path(lower).suffix in SENSITIVE_SUFFIXES
