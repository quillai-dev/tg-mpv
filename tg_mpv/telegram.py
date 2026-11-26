"""Telegram MTProto client management (login, session, connection).

This module owns the Telethon ``TelegramClient`` lifecycle. It never prints
sensitive data (API hash, login codes, 2FA passwords, session bytes).
"""

from __future__ import annotations

import asyncio
import getpass
import sys
from contextlib import asynccontextmanager
from typing import AsyncIterator

from telethon import TelegramClient
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
)

from .config import Config


class TelegramAuthError(Exception):
    """Raised when the Telegram session is not authorized."""


def build_client(config: Config) -> TelegramClient:
    """Construct (but do not connect) a Telethon client for this config."""
    session_path = str(config.session_file.with_suffix(""))  # telethon appends .session
    return TelegramClient(session_path, config.api_id, config.api_hash)


async def interactive_login(config: Config) -> None:
    """Run the interactive login flow: phone -> code -> optional 2FA."""
    client = build_client(config)
    await client.connect()
    try:
        if await client.is_user_authorized():
            me = await client.get_me()
            uname = getattr(me, "username", None) or getattr(me, "first_name", "unknown")
            print(f"Already logged in as {uname}. Session: {config.session_file}")
            return

        phone = input("Telegram phone number (with country code, e.g. +15551234567): ").strip()
        if not phone:
            raise TelegramAuthError("A phone number is required.")

        try:
            sent = await client.send_code_request(phone)
        except PhoneNumberInvalidError as exc:
            raise TelegramAuthError("Invalid phone number.") from exc

        code = input("Login code sent by Telegram: ").strip()
        try:
            await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
        except SessionPasswordNeededError:
            password = getpass.getpass("Two-factor password: ")
            try:
                await client.sign_in(password=password)
            finally:
                # Ensure the password string does not linger longer than needed.
                del password
        except PhoneCodeInvalidError as exc:
            raise TelegramAuthError("The login code was invalid.") from exc

        me = await client.get_me()
        uname = getattr(me, "username", None) or getattr(me, "first_name", "unknown")
        print(f"Login successful as {uname}.")
        print(f"Session saved to: {config.session_file}")
    finally:
        await client.disconnect()


async def logout(config: Config) -> None:
    """Log out and delete the local session."""
    client = build_client(config)
    await client.connect()
    try:
        if await client.is_user_authorized():
            await client.log_out()
            print("Logged out from Telegram.")
        else:
            print("No active session.")
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
    for suffix in ("", "-journal"):
        p = config.session_file.parent / (config.session_file.name + suffix)
        if p.exists():
            p.unlink()
    print(f"Removed session file: {config.session_file}")


async def status(config: Config) -> bool:
    """Print and return whether a valid, authorized session exists."""
    if not config.session_file.exists():
        print("Not logged in. Run: tg-mpv --login")
        return False
    client = build_client(config)
    await client.connect()
    try:
        authorized = await client.is_user_authorized()
        if authorized:
            me = await client.get_me()
            uname = getattr(me, "username", None) or getattr(me, "first_name", "unknown")
            print(f"Logged in as {uname}.")
            print(f"Session file: {config.session_file}")
        else:
            print("Session exists but is not authorized. Run: tg-mpv --login")
        return authorized
    finally:
        await client.disconnect()


async def _connect_with_retry(client: TelegramClient, attempts: int = 4) -> None:
    """Connect to Telegram, retrying transient network failures with backoff."""
    for attempt in range(1, attempts + 1):
        try:
            await client.connect()
            return
        except (ConnectionError, OSError, asyncio.TimeoutError) as exc:
            if attempt == attempts:
                raise TelegramAuthError(
                    f"Could not connect to Telegram ({type(exc).__name__}). "
                    "Check your internet connection and try again."
                ) from exc
            delay = 2 ** (attempt - 1)
            print(
                f"Connection to Telegram failed; retrying in {delay}s "
                f"({attempt}/{attempts - 1})...",
                file=sys.stderr,
            )
            await asyncio.sleep(delay)


@asynccontextmanager
async def connected_client(config: Config) -> AsyncIterator[TelegramClient]:
    """Async context manager yielding a connected, authorized Telethon client."""
    if not config.session_file.exists():
        raise TelegramAuthError(
            "Telegram session is not authorized.\nRun:\n    tg-mpv --login"
        )
    client = build_client(config)
    await _connect_with_retry(client)
    try:
        if not await client.is_user_authorized():
            raise TelegramAuthError(
                "Telegram session is not authorized.\nRun:\n    tg-mpv --login"
            )
        yield client
    finally:
        await client.disconnect()
