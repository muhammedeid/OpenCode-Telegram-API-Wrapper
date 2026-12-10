import asyncio
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession

from server import _load_telegram_config

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


async def main() -> None:
    """Connect using local instinct_session and print a StringSession token."""
    api_id, api_hash, _ = _load_telegram_config()
    client = TelegramClient(str(BASE_DIR / "instinct_session"), api_id, api_hash)
    await client.start()
    try:
        session_string = StringSession.save(client.session)
        print("\nCopy this into your cloud environment variables:")
        print(f"TELEGRAM_SESSION_STRING={session_string}")
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
