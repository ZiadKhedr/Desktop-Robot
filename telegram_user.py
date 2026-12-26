"""Personal Telegram account tools (Telethon + StringSession) for Desktop Robot."""

from __future__ import annotations

import getpass
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession

BASE_DIR = Path(__file__).resolve().parent
SESSION_FILE = BASE_DIR / "telegram_user.session.txt"
SELF_ALIASES = {"me", "myself", "default"}


def _normalize(text: str) -> str:
    """Normalize English/Arabic contact names for reliable matching."""
    s = re.sub(r"\s+", " ", (text or "").strip().lower())
    # Fold Arabic Alef variants, Teh Marbuta, and Alef Maksura via Unicode escapes
    return (
        s.replace("\u0623", "\u0627")
        .replace("\u0625", "\u0627")
        .replace("\u0622", "\u0627")
        .replace("\u0629", "\u0647")
        .replace("\u0649", "\u064a")
    )


def _load_telegram_creds() -> tuple[int, str, str]:
    raw_id = (os.getenv("TELEGRAM_API_ID") or os.getenv("API_ID") or "").strip()
    api_hash = (os.getenv("TELEGRAM_API_HASH") or os.getenv("API_HASH") or "").strip()
    if not raw_id or not api_hash:
        raise ValueError("Add TELEGRAM_API_ID and TELEGRAM_API_HASH to .env first.")

    session_str = os.getenv("TELEGRAM_SESSION", "").strip()
    if not session_str and SESSION_FILE.exists():
        session_str = SESSION_FILE.read_text(encoding="utf-8").strip()
    return int(raw_id), api_hash, session_str


def _normalize_phone(phone: str) -> str:
    p = re.sub(r"[\s\-()]+", "", (phone or "").strip())
    if re.fullmatch(r"01\d{9}", p):
        return "+2" + p
    if re.fullmatch(r"201\d{9}", p):
        return "+" + p
    return p


def telegram_auth_status() -> str:
    """Return a concise status string for personal Telegram configuration."""
    has_tg_id = bool((os.getenv("TELEGRAM_API_ID") or os.getenv("API_ID") or "").strip())
    has_tg_hash = bool((os.getenv("TELEGRAM_API_HASH") or os.getenv("API_HASH") or "").strip())
    has_tg_session = bool((os.getenv("TELEGRAM_SESSION") or "").strip()) or SESSION_FILE.exists()
    return "OK" if (has_tg_id and has_tg_hash and has_tg_session) else "OPTIONAL / NEEDS LOGIN"


async def telegram_login(force: bool = False) -> str:
    """Interactive one-time login that saves a Telethon StringSession locally."""
    api_id, api_hash, existing_session = _load_telegram_creds()
    if not force and existing_session:
        client = TelegramClient(StringSession(existing_session), api_id, api_hash)
        await client.connect()
        try:
            if await client.is_user_authorized():
                me = await client.get_me()
                print(
                    f"Telegram is already signed in as: {me.first_name} "
                    f"(@{me.username or 'no_username'})"
                )
                print(
                    "You can use Telegram directly without signing in again "
                    "(to switch accounts run: python main.py --login-telegram --force)"
                )
                return existing_session
        finally:
            await client.disconnect()

    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            phone = _normalize_phone(
                input("Enter your phone number in international format (e.g. +2010... or 010...): ")
            )
            try:
                await client.send_code_request(phone)
            except FloodWaitError as exc:
                raise RuntimeError(
                    f"Telegram asked to wait {exc.seconds} seconds before requesting a new code."
                ) from exc
            except PhoneNumberInvalidError as exc:
                raise ValueError(
                    f"Phone number '{phone}' is invalid — use international format such as +2010..."
                ) from exc

            code = input("Enter the login code you received on Telegram: ").strip()
            try:
                await client.sign_in(phone, code)
            except SessionPasswordNeededError:
                pw = getpass.getpass("Enter your two-factor authentication (2FA) password: ")
                await client.sign_in(password=pw)
            except PhoneCodeInvalidError as exc:
                raise ValueError(
                    "Invalid login code — make sure you entered the latest code from Telegram."
                ) from exc

        session_str = client.session.save()
        SESSION_FILE.write_text(session_str, encoding="utf-8")
        me = await client.get_me()
        print(f"Successfully signed in as: {me.first_name} (@{me.username or 'no_username'})")
        print(f"Session saved to: {SESSION_FILE}")
        return session_str
    finally:
        await client.disconnect()


@asynccontextmanager
async def connect_telegram():
    """Open a short-lived non-interactive Telegram client connection."""
    api_id, api_hash, session_str = _load_telegram_creds()
    if not session_str:
        raise ValueError(
            "You are not signed in yet! Run 'python main.py --login-telegram' once first."
        )

    client = TelegramClient(StringSession(session_str), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise ValueError(
                "Telegram session expired or invalid. Run 'python main.py --login-telegram --force'."
            )
        yield client
    finally:
        await client.disconnect()


async def find_chat(tg: TelegramClient, recipient: str) -> tuple[Any, str]:
    """Find a Telegram contact or group by name, @username, phone number, or 'me'."""
    raw = (recipient or "").strip()
    norm = _normalize(raw)
    if not raw or norm in {_normalize(a) for a in SELF_ALIASES}:
        return "me", "Saved Messages (me)"
    if raw.startswith(("@", "+")):
        return raw, raw
    if re.fullmatch(r"-?\d+", raw):
        return int(raw), raw

    dialogs: list[tuple[Any, str]] = []
    async for d in tg.iter_dialogs(limit=80):
        name = (d.name or "").strip()
        if name:
            dialogs.append((d.entity, name))

    exact = [(e, n) for e, n in dialogs if _normalize(n) == norm]
    if len(exact) == 1:
        return exact[0]

    partial = [
        (e, n)
        for e, n in dialogs
        if norm and (norm in _normalize(n) or _normalize(n) in norm)
    ]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(n for _, n in partial[:5])
        return None, f"Multiple chats match that name ({names}). Please specify which one."
    return None, f"No Telegram chat found matching '{raw}'."


async def send_telegram_message(text: str, recipient: str = "me") -> str:
    """Send a Telegram message from the user's personal account."""
    try:
        async with connect_telegram() as tg:
            target, label = await find_chat(tg, recipient)
            if target is None:
                return label
            await tg.send_message(target, text)
            return f"Message sent from your account to '{label}' successfully."
    except Exception as exc:
        return f"Error sending Telegram message: {exc}"


async def read_telegram_messages(chat: str = "all", limit: int = 5) -> str:
    """Read recent Telegram messages from all chats or a specific contact/group."""
    try:
        limit = max(1, min(int(limit), 15))
        async with connect_telegram() as tg:
            clean_chat = (chat or "").strip()
            if clean_chat and clean_chat.lower() not in {"all", "recent"}:
                target, label = await find_chat(tg, clean_chat)
                if target is None:
                    return label
                lines = []
                async for msg in tg.iter_messages(target, limit=limit):
                    body = (msg.text or "").strip()
                    if body:
                        who = "Me" if msg.out else label
                        lines.append(f"{who}: {body}")
                return (
                    "\n".join(reversed(lines))
                    if lines
                    else f"No recent text messages in '{label}'."
                )

            lines = []
            async for d in tg.iter_dialogs(limit=limit):
                msg = d.message
                body = (getattr(msg, "text", None) or "").strip()
                if body:
                    who = "Me" if getattr(msg, "out", False) else (d.name or "Unknown")
                    lines.append(f"[{d.name}] {who}: {body}")
            return "\n".join(lines) if lines else "No recent messages."
    except Exception as exc:
        return f"Error reading Telegram messages: {exc}"


async def list_telegram_chats(limit: int = 15) -> str:
    """List recent contacts and groups from the user's personal Telegram account."""
    try:
        limit = max(1, min(int(limit), 30))
        async with connect_telegram() as tg:
            lines = []
            async for d in tg.iter_dialogs(limit=limit):
                name = (d.name or "Unknown").strip()
                uname = getattr(d.entity, "username", None)
                lines.append(f"- {name}" + (f" (@{uname})" if uname else ""))
            return "Recent Telegram chats:\n" + "\n".join(lines) if lines else "No chats found."
    except Exception as exc:
        return f"Error fetching Telegram chats: {exc}"


MY_TELEGRAM_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "send_telegram_message",
            "description": (
                "Send a Telegram message from the user's personal account to a contact, "
                "group, @username, or 'me'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Exact message text to send."},
                    "recipient": {
                        "type": "string",
                        "description": "Person name, group name, @username, or 'me'.",
                        "default": "me",
                    },
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_telegram_messages",
            "description": "Read recent Telegram messages from all chats or from a specific person/group.",
            "parameters": {
                "type": "object",
                "properties": {
                    "chat": {
                        "type": "string",
                        "description": "Person/group name, or 'all' for recent chats.",
                        "default": "all",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "How many messages to read (1-15).",
                        "default": 5,
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_telegram_chats",
            "description": "List recent contacts and groups from the user's personal Telegram account.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "How many chats to list (1-30).",
                        "default": 15,
                    },
                },
            },
        },
    },
]


async def run_my_telegram_tool(name: str, args: dict[str, Any]) -> str:
    """Dispatch a tool call to the matching personal Telegram helper."""
    if name == "send_telegram_message":
        return await send_telegram_message(
            text=str(args.get("text", "")),
            recipient=str(args.get("recipient", "me")),
        )
    if name == "read_telegram_messages":
        return await read_telegram_messages(
            chat=str(args.get("chat", "all")),
            limit=int(args.get("limit", 5)),
        )
    if name == "list_telegram_chats":
        return await list_telegram_chats(int(args.get("limit", 15)))
    return f"Unknown Telegram tool: {name}"
