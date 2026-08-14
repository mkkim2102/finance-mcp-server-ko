"""MCP tools for reading a personal Telegram account through Telethon."""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from mcp.server import MCPServer
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.messages import GetFullChatRequest
from telethon.tl.types import (
    Channel,
    Chat,
    InputMessagesFilterDocument,
    InputMessagesFilterMusic,
    InputMessagesFilterPhotos,
    InputMessagesFilterVideo,
    User,
)

load_dotenv(Path(__file__).with_name(".env"))

DEFAULT_LOOKBACK_DAYS = 7

mcp = MCPServer("Telegram MCP Server")
_client: TelegramClient | None = None
_client_lock = asyncio.Lock()


def _credentials() -> tuple[int, str, str]:
    missing = [name for name in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_SESSION") if not os.getenv(name)]
    if missing:
        raise RuntimeError("Missing Telegram configuration: " + ", ".join(missing) + ". Set these values in .env.")
    try:
        api_id = int(os.environ["TELEGRAM_API_ID"])
    except ValueError as exc:
        raise RuntimeError("TELEGRAM_API_ID must be an integer.") from exc
    return api_id, os.environ["TELEGRAM_API_HASH"], os.environ["TELEGRAM_SESSION"]


async def _get_client() -> TelegramClient:
    global _client
    async with _client_lock:
        if _client is None:
            api_id, api_hash, session = _credentials()
            _client = TelegramClient(StringSession(session), api_id, api_hash)
        if not _client.is_connected():
            await _client.connect()
        if not await _client.is_user_authorized():
            raise RuntimeError("The Telegram session is not authorized. Run auth_login.py and update .env.")
        return _client


def _date(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


async def _resolve_entity(client: TelegramClient, chat: str | int) -> Any:
    """Resolve a username, title, or numeric/marked chat ID to a Telethon entity.

    Telethon's entity cache is only populated by prior dialog/message iteration, so a
    plain numeric ID can fail to resolve on a fresh session. Fall back to scanning the
    user's dialogs by ID before giving up.
    """
    target = int(chat) if str(chat).lstrip("-").isdigit() else chat
    try:
        return await client.get_entity(target)
    except (ValueError, TypeError):
        if isinstance(target, int):
            async for dialog in client.iter_dialogs():
                if dialog.entity.id == target:
                    return dialog.entity
        raise ValueError(f"Could not resolve chat {chat!r}. Try list_dialogs first, or use its username.") from None


def _effective_since_date(since_date: datetime | None) -> datetime:
    if since_date is None:
        return datetime.now(timezone.utc) - timedelta(days=DEFAULT_LOOKBACK_DAYS)
    if since_date.tzinfo is None:
        return since_date.replace(tzinfo=timezone.utc)
    return since_date


def _entity_type(entity: Any) -> str:
    if isinstance(entity, User):
        return "user"
    if isinstance(entity, Channel):
        return "supergroup" if entity.megagroup else "channel"
    if isinstance(entity, Chat):
        return "group"
    return "unknown"


def _entity_title(entity: Any) -> str:
    if isinstance(entity, User):
        return " ".join(part for part in (entity.first_name, entity.last_name) if part) or str(entity.id)
    return getattr(entity, "title", None) or str(getattr(entity, "id", ""))


def _sender(message: Any) -> tuple[str | None, int | None]:
    sender = getattr(message, "sender", None)
    if sender is None:
        return None, getattr(message, "sender_id", None)
    return _entity_title(sender), getattr(sender, "id", getattr(message, "sender_id", None))


def _media_type(message: Any) -> str | None:
    if getattr(message, "photo", None):
        return "photo"
    if getattr(message, "video", None):
        return "video"
    if getattr(message, "audio", None):
        return "audio"
    if getattr(message, "document", None):
        return "document"
    if getattr(message, "media", None):
        return type(message.media).__name__.removesuffix("Media")
    return None


def _message_summary(message: Any, include_chat: Any | None = None) -> dict[str, Any]:
    sender_name, sender_id = _sender(message)
    result: dict[str, Any] = {
        "id": message.id,
        "date": _date(message.date),
        "sender_name": sender_name,
        "sender_id": sender_id,
        "text": message.message or "",
        "has_media": bool(message.media),
        "media_type": _media_type(message),
    }
    if include_chat is not None:
        result.update({"chat_id": include_chat.id, "chat_title": _entity_title(include_chat)})
    return result


async def list_dialogs_data(chat_type: str = "all") -> list[dict[str, Any]]:
    """Return dialogs with IDs, titles, usernames, types, and unread counts."""
    client = await _get_client()
    allowed = {"all", "channel", "group", "user"}
    if chat_type not in allowed:
        raise ValueError("chat_type must be one of: all, channel, group, user")
    result = []
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        kind = _entity_type(entity)
        if chat_type != "all" and kind not in ({"group", "supergroup"} if chat_type == "group" else {chat_type}):
            continue
        result.append({"id": entity.id, "title": _entity_title(entity), "username": getattr(entity, "username", None), "type": kind, "unread_count": dialog.unread_count})
    return result


async def get_channel_info_data(chat: str | int) -> dict[str, Any]:
    """Resolve a Telegram username or numeric ID and return its title, about text, member count, and type."""
    client = await _get_client()
    entity = await _resolve_entity(client, chat)
    about = getattr(entity, "about", None)
    member_count = getattr(entity, "participants_count", None)
    if isinstance(entity, Channel):
        full = await client(GetFullChannelRequest(entity))
        about = full.full_chat.about or about
        member_count = full.full_chat.participants_count or member_count
    elif isinstance(entity, Chat):
        full = await client(GetFullChatRequest(entity.id))
        about = full.full_chat.about or about
        member_count = getattr(full.full_chat, "participants_count", None) or member_count
    return {"id": entity.id, "title": _entity_title(entity), "description": about, "member_count": member_count, "type": _entity_type(entity), "username": getattr(entity, "username", None)}


async def get_messages_data(chat: str | int, limit: int = 50, since_date: datetime | None = None, offset_id: int = 0) -> list[dict[str, Any]]:
    """Fetch recent messages from one Telegram chat, optionally after a date and message offset."""
    client = await _get_client()
    entity = await _resolve_entity(client, chat)
    since_date = _effective_since_date(since_date)
    messages = client.iter_messages(entity, limit=min(max(limit, 1), 200), offset_id=offset_id)
    result = []
    async for message in messages:
        if message.date and message.date < since_date:
            continue
        result.append(_message_summary(message))
    return result


async def search_messages_data(query: str, chat: str | int | None = None, limit: int = 50, since_date: datetime | None = None) -> list[dict[str, Any]]:
    """Search message text globally or within one Telegram chat and return matching message summaries."""
    client = await _get_client()
    since_date = _effective_since_date(since_date)
    capped = min(max(limit, 1), 200)
    entities = []
    if chat is not None:
        entities = [await _resolve_entity(client, chat)]
    else:
        async for dialog in client.iter_dialogs():
            entities.append(dialog.entity)
    result = []
    for entity in entities:
        async for message in client.iter_messages(entity, search=query, limit=capped):
            if message.date and message.date < since_date:
                continue
            result.append(_message_summary(message, entity))
            if len(result) >= capped:
                return result
    return result


def _file_info(message: Any) -> tuple[str | None, str | None, int | None]:
    file = getattr(message, "file", None)
    if not file:
        return None, None, None
    return getattr(file, "name", None), getattr(file, "mime_type", None), getattr(file, "size", None)


async def search_files_data(query: str | None = None, chat: str | int | None = None, file_type: str = "document", limit: int = 30, since_date: datetime | None = None) -> list[dict[str, Any]]:
    """Find Telegram messages carrying documents, photos, videos, audio, or any media, globally or in one chat."""
    client = await _get_client()
    since_date = _effective_since_date(since_date)
    filters = {"document": InputMessagesFilterDocument, "photo": InputMessagesFilterPhotos, "video": InputMessagesFilterVideo, "audio": InputMessagesFilterMusic, "any": None}
    if file_type not in filters:
        raise ValueError("file_type must be one of: document, photo, video, audio, any")
    capped = min(max(limit, 1), 200)
    entities = [await _resolve_entity(client, chat)] if chat is not None else [dialog.entity async for dialog in client.iter_dialogs()]
    result = []
    for entity in entities:
        kwargs: dict[str, Any] = {"limit": capped, "filter": filters[file_type]() if filters[file_type] else None}
        if query:
            kwargs["search"] = query
        async for message in client.iter_messages(entity, **kwargs):
            if message.date and message.date < since_date:
                continue
            if not message.media:
                continue
            filename, mime_type, size = _file_info(message)
            sender_name, _ = _sender(message)
            result.append({"id": message.id, "chat_id": entity.id, "chat_title": _entity_title(entity), "date": _date(message.date), "filename": filename, "mime_type": mime_type, "size_bytes": size, "caption": message.message or "", "sender_name": sender_name, "media_type": _media_type(message)})
            if len(result) >= capped:
                return result
    return result


async def download_file_data(chat: str | int, message_id: int, dest_dir: str | None = None) -> dict[str, Any]:
    """Download a media-bearing Telegram message into a safe local directory and return its absolute path and metadata."""
    client = await _get_client()
    entity = await _resolve_entity(client, chat)
    message = await client.get_messages(entity, ids=message_id)
    if not message or not message.media:
        raise ValueError("The requested message does not contain downloadable media.")
    filename, mime_type, size = _file_info(message)
    safe_name = Path(filename or f"telegram-{message_id}").name
    safe_name = re.sub(r"[^A-Za-z0-9._ -]", "_", safe_name).strip(" .") or f"telegram-{message_id}"
    safe_root = Path(__file__).with_name("downloads").resolve()
    if dest_dir:
        directory = (safe_root / Path(dest_dir).expanduser()).resolve()
        if not directory.is_relative_to(safe_root):
            raise ValueError(f"dest_dir must be within the safe downloads directory: {safe_root}")
    else:
        directory = safe_root
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / safe_name
    if target.exists():
        stem, suffix = Path(safe_name).stem, Path(safe_name).suffix
        n = 1
        while target.exists():
            target = directory / f"{stem}-{message_id}-{n}{suffix}"
            n += 1
    downloaded = await client.download_media(message, file=str(target))
    if not downloaded:
        raise RuntimeError("Telegram did not return a downloaded file path.")
    absolute = Path(downloaded).resolve()
    if mime_type is None:
        mime_type = mimetypes.guess_type(absolute.name)[0]
    return {"local_path": str(absolute), "filename": absolute.name, "mime_type": mime_type, "size_bytes": size if size is not None else absolute.stat().st_size}


@mcp.tool()
async def list_dialogs(chat_type: str = "all") -> list[dict[str, Any]]:
    """List Telegram dialogs. chat_type filters to all, channel, group (including supergroups), or user."""
    return await list_dialogs_data(chat_type)


@mcp.tool()
async def get_channel_info(chat: str | int) -> dict[str, Any]:
    """Get title, description/about, member count, type, and username for a chat.

    `chat` may be a @username, a numeric/marked (-100...) chat ID from list_dialogs,
    or (best-effort) a chat title. If resolution by ID fails on a fresh session, call
    list_dialogs first to warm the client's entity cache, then retry.
    """
    return await get_channel_info_data(chat)


@mcp.tool()
async def get_messages(chat: str | int, limit: int = 50, since_date: datetime | None = None, offset_id: int = 0) -> list[dict[str, Any]]:
    """Get up to 200 recent messages from one chat, newest first.

    `chat`: @username, numeric/marked chat ID (see get_channel_info for resolution
    notes), or title. `since_date`: optional cutoff, ISO 8601 (e.g. "2026-08-01" or
    "2026-08-01T00:00:00+09:00"); results default to the last 7 days when it is
    omitted. Pass an explicit date to look further back; a very old date effectively
    means all history. A value with no timezone is treated as UTC.
    `offset_id`: only return messages with an ID strictly below this one, useful for
    paging backward through history. Returns each message's id, ISO date, sender
    name/id, text, has_media, and media_type.
    """
    return await get_messages_data(chat, limit, since_date, offset_id)


@mcp.tool()
async def search_messages(query: str, chat: str | int | None = None, limit: int = 50, since_date: datetime | None = None) -> list[dict[str, Any]]:
    """Search message text globally or in one chat; omit chat for a global search.

    `since_date`: optional ISO 8601 cutoff (e.g. "2026-01-01"). Results default to
    the last 7 days when omitted. Pass an explicit date to look further back; a very
    old date effectively means all history. A value with no timezone is treated as UTC.
    Global search (no `chat`) scans dialogs one at a time and stops once `limit`
    results are collected, so results favor whichever dialogs are scanned first
    rather than being ranked by relevance or recency across the whole account.
    """
    return await search_messages_data(query, chat, limit, since_date)


@mcp.tool()
async def search_files(query: str | None = None, chat: str | int | None = None, file_type: str = "document", limit: int = 30, since_date: datetime | None = None) -> list[dict[str, Any]]:
    """Find messages carrying files, globally or in one chat.

    `file_type`: "document" (general files/PDFs), "photo", "video", "audio" (Telegram
    music/audio files only — voice notes and video notes are excluded), or "any".
    `since_date`: optional ISO 8601 cutoff (e.g. "2026-01-01"). Results default to
    the last 7 days when omitted. Pass an explicit date to look further back; a very
    old date effectively means all history. A value with no timezone is treated as UTC.
    Same global-search caveat as search_messages: results are scanned dialog-by-dialog,
    not ranked account-wide. Returns per match: message id, chat id/title, date,
    filename, mime_type, size_bytes, caption, sender_name, media_type.
    """
    return await search_files_data(query, chat, file_type, limit, since_date)


@mcp.tool()
async def download_file(chat: str | int, message_id: int, dest_dir: str | None = None) -> dict[str, Any]:
    """Download the file attached to one message to local disk and return its path.

    Saves under this project's downloads/ folder by default; `dest_dir` selects a
    subdirectory within that downloads/ folder (relative paths, `..`, and absolute
    paths that resolve outside it are rejected). The filename is sanitized and
    de-duplicated against existing files in the target directory.
    """
    return await download_file_data(chat, message_id, dest_dir)


@mcp.tool()
async def test_connection() -> dict[str, Any]:
    """Check that Telegram credentials are present, the StringSession connects, and the account is authorized."""
    client = await _get_client()
    me = await client.get_me()
    return {"ok": True, "connected": client.is_connected(), "authorized": True, "user_id": me.id if me else None, "user_name": _entity_title(me) if me else None}


if __name__ == "__main__":
    mcp.run(transport="stdio")
