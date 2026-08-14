"""Interactive one-time Telegram user-account login."""

import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession

load_dotenv(Path(__file__).with_name(".env"))


async def main() -> None:
    api_id_value = os.getenv("TELEGRAM_API_ID")
    api_hash = os.getenv("TELEGRAM_API_HASH")
    if not api_id_value or not api_hash:
        raise SystemExit("Set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env before running this script.")
    try:
        api_id = int(api_id_value)
    except ValueError as exc:
        raise SystemExit("TELEGRAM_API_ID must be an integer.") from exc
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.start()
    session = client.session.save()
    print("Login successful. Paste this value into TELEGRAM_SESSION in .env:")
    print(session)
    print("Keep it secret: it grants access to your Telegram account.")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
