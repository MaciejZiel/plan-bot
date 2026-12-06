"""Command-line entry point: ``plan-bot run|console|migrate|healthcheck``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from plan_bot.config import ConfigError, Settings
from plan_bot.logging_setup import configure_logging


def _moment(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=Settings.from_env().timezone)
    return moment


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="plan-bot",
        description="University timetable bot for Telegram and Discord, driven by ICS feeds.",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="start the Telegram and/or Discord bot (default)")
    sub.add_parser("migrate", help="apply database migrations and exit")
    sub.add_parser(
        "healthcheck",
        help="exit 0 if the running bot's scheduler ticked recently (reads the heartbeat file)",
    )
    console = sub.add_parser("console", help="chat with the bot in this terminal")
    console.add_argument(
        "--at",
        type=_moment,
        default=None,
        help="pretend the current time is this ISO timestamp, e.g. 2026-10-12T08:00",
    )
    return parser


def healthcheck(settings: Settings) -> int:
    """Exit status for Docker's HEALTHCHECK: 0 healthy, 1 not (2 is reserved there)."""
    if not settings.heartbeat_file:
        print("healthcheck: PLAN_BOT_HEARTBEAT_FILE is not set")
        return 1
    try:
        age = time.time() - Path(settings.heartbeat_file).stat().st_mtime
    except FileNotFoundError:
        print("healthcheck: no scheduler tick yet")
        return 1
    if age > settings.stale_after_seconds:
        print(f"healthcheck: no scheduler tick for {age:.0f} s")
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}")
        return 1 if args.command == "healthcheck" else 2
    command = args.command or "run"
    if command == "healthcheck":
        return healthcheck(settings)
    configure_logging(settings.log_level, settings.log_format)
    if command == "console":
        from plan_bot.console import run_console

        logging.getLogger().setLevel(logging.WARNING)
        asyncio.run(run_console(settings, start_at=args.at))
    elif command == "migrate":
        from plan_bot.db import upgrade

        upgrade(settings.database_url)
    else:
        from plan_bot.runner import run_bots

        try:
            asyncio.run(run_bots(settings))
        except RuntimeError as exc:
            print(f"error: {exc}")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
