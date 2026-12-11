"""Print the demo chat used in the README, produced by the real bot code.

The replies come from ``CommandRouter`` and ``BotService`` with the bundled fictional
timetable and a fixed clock; nothing talks to Discord or Telegram. Text is what Telegram
and the console show (Discord shows the same views as embeds).
``tests/test_readme.py`` fails when the README copy drifts from this output.

    uv run python scripts/demo_transcript.py
"""

from __future__ import annotations

import asyncio
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from plan_bot.commands import CommandRouter
from plan_bot.config import Settings
from plan_bot.db import create_engine, migrate, session_factory
from plan_bot.fetch import demo_calendar
from plan_bot.repository import ChatRef, Repository
from plan_bot.service import BotService
from plan_bot.views import View

TZ = ZoneInfo("Europe/Warsaw")
FEED = "https://timetable.example.edu/ical/your-personal-token.ics"
CHAT = ChatRef("telegram", "1")

# Edits to the fictional feed, to show a change alert: one lab moves room, one class is off.
EDITS = """BEGIN:VEVENT
UID:os-lab-l1@northbridge.example
RECURRENCE-ID;TZID=Europe/Warsaw:20261014T104500
DTSTART;TZID=Europe/Warsaw:20261014T104500
DTEND;TZID=Europe/Warsaw:20261014T121500
SUMMARY:Operating Systems (lab)
LOCATION:Lab 312
CATEGORIES:L1
END:VEVENT
BEGIN:VEVENT
UID:dm-ex-c1@northbridge.example
RECURRENCE-ID;TZID=Europe/Warsaw:20261015T160000
DTSTART;TZID=Europe/Warsaw:20261015T160000
DTEND;TZID=Europe/Warsaw:20261015T173000
SUMMARY:Discrete Mathematics (exercises)
CATEGORIES:C1
STATUS:CANCELLED
END:VEVENT
END:VCALENDAR
"""


@dataclass
class Clock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now


class Feeds:
    def __init__(self) -> None:
        self.edited = False

    async def fetch(self, url: str) -> bytes:
        data = demo_calendar().decode()
        if self.edited:
            data = data.replace("END:VCALENDAR", EDITS.replace("\n", "\r\n"), 1)
        return data.encode()


class Transcript:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.lines: list[str] = []

    def add(self, who: str, text: str) -> None:
        first, *rest = text.splitlines() or [""]
        self.lines.append(f"{self.clock.now:%H:%M} {who} > {first}")
        self.lines.extend(f"{'':{len(who) + 9}}{line}".rstrip() for line in rest)
        if who == "bot":
            self.lines.append("")

    async def send(self, chat: ChatRef, text: str, view: View | None = None) -> None:
        self.add("bot", text)


async def transcript() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        url = f"sqlite+aiosqlite:///{Path(tmp) / 'demo.db'}"
        await migrate(url)
        engine = create_engine(url)
        try:
            clock = Clock(datetime(2026, 10, 12, 7, 41, tzinfo=TZ))
            feeds = Feeds()
            chat = Transcript(clock)
            service = BotService(
                Repository(session_factory(engine)),
                feeds,
                Settings(database_url=url, timezone=TZ),
                clock=clock,
                notifier=chat,
            )
            router = CommandRouter(service)
            for command in (f"/subscribe {FEED}", "/filter L1,C1", "/next", "/remind start off"):
                chat.add("you", command)
                chat.add("bot", await router.handle_text(CHAT, command) or "")
            clock.now = datetime(2026, 10, 12, 8, 15, tzinfo=TZ)
            await service.send_due_reminders(clock.now)
            clock.now = datetime(2026, 10, 12, 13, 2, tzinfo=TZ)
            feeds.edited = True
            await service.refresh_due(clock.now)
        finally:
            await engine.dispose()
    return "\n".join(chat.lines).rstrip() + "\n"


if __name__ == "__main__":
    print(asyncio.run(transcript()), end="")
