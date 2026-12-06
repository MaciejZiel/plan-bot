"""Pushes that fail are retried a bounded number of times and never sent twice."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import aiohttp
import discord
import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from plan_bot.adapters.discord import DiscordAdapter, user_chat
from plan_bot.adapters.telegram import TelegramAdapter, TelegramError
from plan_bot.commands import CommandRouter
from plan_bot.config import Settings
from plan_bot.repository import ChatRef, Repository
from plan_bot.runner import MultiNotifier
from plan_bot.service import (
    MAX_DELIVERY_ATTEMPTS,
    BotService,
    MaybeDelivered,
    NotificationsBlocked,
)
from plan_bot.views import View
from tests.conftest import FakeClock, FakeFeeds, fixture_bytes, warsaw

CHAT = ChatRef("telegram", "100")
# The demo lecture starts at 08:30; the 15-minute reminder is due from 08:15.
DUE = warsaw(2026, 10, 12, 8, 16)


class FlakyNotifier:
    """Fails the first ``failures`` sends, then delivers; records every attempt."""

    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.attempts: list[tuple[ChatRef, str]] = []
        self.delivered: list[tuple[ChatRef, str]] = []

    async def send(self, chat: ChatRef, text: str, view: View | None = None) -> None:
        self.attempts.append((chat, text))
        if len(self.attempts) <= self.failures:
            raise RuntimeError("platform down")
        self.delivered.append((chat, text))


def make_service(repo: Repository, settings: Settings, notifier: Any) -> BotService:
    return BotService(repo, FakeFeeds(), settings, clock=FakeClock(DUE), notifier=notifier)


async def lecture_only(service: BotService, chat: ChatRef = CHAT) -> None:
    await service.set_feed(chat, "demo")
    await service.set_filter(chat, "L1")
    await service.set_reminder(chat, "start off")


async def test_a_failed_reminder_is_sent_on_a_later_tick(
    repo: Repository, settings: Settings
) -> None:
    notifier = FlakyNotifier(failures=1)
    service = make_service(repo, settings, notifier)
    await lecture_only(service)
    assert await service.send_due_reminders(DUE) == 0
    assert notifier.delivered == []
    assert await service.send_due_reminders(DUE + timedelta(seconds=30)) == 1
    assert len(notifier.delivered) == 1
    assert notifier.delivered[0][1].startswith("Reminder: Algorithms and Data Structures")
    # Delivered once: later ticks leave it alone.
    assert await service.send_due_reminders(DUE + timedelta(seconds=60)) == 0
    assert len(notifier.attempts) == 2


async def test_retries_back_off_and_stop(repo: Repository, settings: Settings) -> None:
    notifier = FlakyNotifier(failures=1000)
    service = make_service(repo, settings, notifier)
    await lecture_only(service)
    tried_at: list[datetime] = []
    now = DUE
    while now < warsaw(2026, 10, 12, 8, 30):  # every tick until the class starts
        before = len(notifier.attempts)
        await service.send_due_reminders(now)
        if len(notifier.attempts) > before:
            tried_at.append(now)
        now += timedelta(seconds=30)
    assert len(tried_at) == MAX_DELIVERY_ATTEMPTS == 3
    assert [t - DUE for t in tried_at] == [
        timedelta(0),
        timedelta(seconds=30),
        timedelta(seconds=90),
    ]


async def test_a_failed_weekly_summary_is_retried_once_delivered(
    repo: Repository, settings: Settings
) -> None:
    notifier = FlakyNotifier(failures=1)
    service = make_service(repo, settings, notifier)
    await service.set_feed(CHAT, "demo")
    sunday = warsaw(2026, 10, 18, 18, 5)
    assert await service.send_weekly_summaries(sunday) == 0
    assert await service.send_weekly_summaries(sunday + timedelta(seconds=30)) == 1
    assert await service.send_weekly_summaries(sunday + timedelta(seconds=60)) == 0
    assert len(notifier.delivered) == 1


async def test_a_partly_delivered_message_is_not_sent_again(
    repo: Repository, settings: Settings
) -> None:
    attempts: list[str] = []

    async def half(chat: ChatRef, text: str, view: View | None = None) -> None:
        attempts.append(text)
        raise MaybeDelivered("2 of 3 parts sent")

    service = make_service(repo, settings, SimpleNamespace(send=half))
    await lecture_only(service)
    assert await service.send_due_reminders(DUE) == 1
    assert await service.send_due_reminders(DUE + timedelta(seconds=30)) == 0
    assert len(attempts) == 1


# ------------------------------------------------- both transports, real adapters


@dataclass
class FakeTelegramApi:
    """Stands in for :class:`TelegramApi`; ``errors`` are raised by the next sends, in order."""

    errors: list[Exception | None] = field(default_factory=list)
    sent: list[tuple[str, str]] = field(default_factory=list)

    async def send_message(self, chat_id: str, text: str, reply_markup: Any = None) -> None:
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        self.sent.append((chat_id, text))


@dataclass
class FakeDiscordUser:
    errors: list[Exception | None] = field(default_factory=list)
    sent: list[dict[str, Any]] = field(default_factory=list)

    async def send(self, **kwargs: Any) -> None:
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        self.sent.append(kwargs)


class _Resp:
    status = 503
    reason = "Service Unavailable"


def discord_outage() -> discord.HTTPException:
    return discord.HTTPException(_Resp(), "upstream connect error")


def telegram_outage() -> TelegramError:
    return TelegramError("sendMessage: Bad Gateway", error_code=502)


@pytest.fixture
def transports(
    repo: Repository, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> tuple[BotService, FakeTelegramApi, FakeDiscordUser]:
    notifier = MultiNotifier()
    service = make_service(repo, settings, notifier)
    router = CommandRouter(service)
    telegram_api = FakeTelegramApi()
    notifier.register(TelegramAdapter(telegram_api, router))  # type: ignore[arg-type]
    discord_bot = DiscordAdapter(router, "not-a-real-token")
    dm = FakeDiscordUser()
    monkeypatch.setattr(discord_bot.client, "get_user", lambda _id: dm)
    notifier.register(discord_bot)
    return service, telegram_api, dm


async def test_one_transport_failing_does_not_repeat_the_other(
    transports: tuple[BotService, FakeTelegramApi, FakeDiscordUser],
) -> None:
    service, telegram, dm = transports
    await lecture_only(service, CHAT)
    await lecture_only(service, user_chat(7))
    dm.errors = [discord_outage()]
    assert await service.send_due_reminders(DUE) == 1
    assert len(telegram.sent) == 1
    assert dm.sent == []
    assert await service.send_due_reminders(DUE + timedelta(seconds=30)) == 1
    assert len(dm.sent) == 1
    assert await service.send_due_reminders(DUE + timedelta(seconds=60)) == 0
    assert (len(telegram.sent), len(dm.sent)) == (1, 1)


async def test_telegram_failure_mid_chat_retries_only_what_was_not_sent(
    transports: tuple[BotService, FakeTelegramApi, FakeDiscordUser],
) -> None:
    service, telegram, _ = transports
    await service.set_feed(CHAT, "demo")  # no filter: both 10:15 labs are due together
    await service.set_reminder(CHAT, "start off")
    at = warsaw(2026, 10, 12, 10, 1)
    telegram.errors = [None, telegram_outage()]
    assert await service.send_due_reminders(at) == 1
    assert await service.send_due_reminders(at + timedelta(seconds=30)) == 1
    assert await service.send_due_reminders(at + timedelta(seconds=60)) == 0
    first, second = (text for _, text in telegram.sent)
    assert first != second
    assert "Lab" in first
    assert "Lab" in second


async def test_a_telegram_message_cut_short_counts_as_delivered(
    transports: tuple[BotService, FakeTelegramApi, FakeDiscordUser],
) -> None:
    service, telegram, _ = transports
    adapter = service.notifier.adapters["telegram"]  # type: ignore[attr-defined]
    telegram.errors = [None, telegram_outage()]
    with pytest.raises(MaybeDelivered):
        await adapter.send(CHAT, "x" * 5000)  # two parts; the second one fails
    assert len(telegram.sent) == 1


async def test_a_discord_message_cut_short_counts_as_delivered(
    transports: tuple[BotService, FakeTelegramApi, FakeDiscordUser],
) -> None:
    service, _, dm = transports
    adapter = service.notifier.adapters["discord"]  # type: ignore[attr-defined]
    dm.errors = [None, discord_outage()]
    with pytest.raises(MaybeDelivered):
        await adapter.send(user_chat(7), "x" * 5000)
    assert len(dm.sent) == 1


# --------------------------------------------------------------- query count


@pytest.fixture
def statements(engine: AsyncEngine) -> Iterator[list[str]]:
    seen: list[str] = []

    def count(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", count)
    yield seen
    event.remove(engine.sync_engine, "before_cursor_execute", count)


async def test_reminder_tick_queries_do_not_grow_with_chats(
    repo: Repository, settings: Settings, statements: list[str]
) -> None:
    service = make_service(repo, settings, FlakyNotifier())
    quiet = warsaw(2026, 10, 12, 6, 0)  # nothing due at 06:00

    async def queries_per_tick() -> int:
        statements.clear()
        await service.send_due_reminders(quiet)
        return len(statements)

    await service.set_feed(ChatRef("telegram", "1"), "demo")
    one_chat = await queries_per_tick()
    for n in range(2, 22):
        await service.set_feed(ChatRef("telegram", str(n)), "demo")
    assert await queries_per_tick() == one_chat <= 3


async def test_a_reupload_notice_to_closed_dms_is_not_retried_every_tick(
    repo: Repository, settings: Settings
) -> None:
    attempts: list[str] = []

    async def closed(chat: ChatRef, text: str, view: View | None = None) -> None:
        attempts.append(text)
        raise NotificationsBlocked("DMs are closed")

    service = make_service(repo, settings, SimpleNamespace(send=closed))
    chat = user_chat(9)
    data = fixture_bytes("edits_before.ics")

    async def read() -> bytes:
        return data

    await service.upload_feed(chat, "plan.ics", "text/calendar", len(data), read)
    await repo.update(chat, parser_version=0)
    for tick in range(3):
        await service.send_reupload_notices(DUE + timedelta(seconds=30 * tick))
    assert len(attempts) == 1
    sub = await repo.get(chat)
    assert sub is not None  # the timetable stays; only pushes are off


async def test_a_timed_out_send_is_not_repeated(
    transports: tuple[BotService, FakeTelegramApi, FakeDiscordUser],
) -> None:
    # The platform may have accepted the message before the answer timed out.
    service, telegram, dm = transports
    await lecture_only(service, CHAT)
    await lecture_only(service, user_chat(7))
    telegram.errors = [TelegramError("sendMessage timed out", timed_out=True)]
    dm.errors = [TimeoutError()]
    assert await service.send_due_reminders(DUE) == 2
    assert await service.send_due_reminders(DUE + timedelta(seconds=30)) == 0
    assert (len(telegram.sent), len(dm.sent)) == (0, 0)


async def test_a_slow_send_does_not_hold_up_a_parallel_pass(
    repo: Repository, settings: Settings
) -> None:
    release = asyncio.Event()
    delivered: list[ChatRef] = []

    async def send(chat: ChatRef, text: str, view: View | None = None) -> None:
        if chat == CHAT:
            await release.wait()
        delivered.append(chat)

    service = make_service(repo, settings, SimpleNamespace(send=send))
    other = ChatRef("telegram", "200")
    await lecture_only(service, CHAT)
    await lecture_only(service, other)
    first = asyncio.create_task(service.send_due_reminders(DUE))
    await asyncio.sleep(0)  # the first pass is now stuck sending to CHAT
    assert await asyncio.wait_for(service.send_due_reminders(DUE), timeout=2) == 1
    release.set()
    assert await first == 1
    assert sorted(delivered, key=str) == [CHAT, other]


async def test_a_failed_database_write_neither_stops_the_pass_nor_resends(
    repo: Repository, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifier = FlakyNotifier()
    service = make_service(repo, settings, notifier)
    await lecture_only(service, CHAT)
    await lecture_only(service, ChatRef("telegram", "200"))
    real = repo.mark_reminded
    calls = 0

    async def flaky_mark(subscription_id: int, key: str, start: datetime) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("INSERT", {}, Exception("database is locked"))
        return await real(subscription_id, key, start)

    monkeypatch.setattr(repo, "mark_reminded", flaky_mark)
    assert await service.send_due_reminders(DUE) == 2
    assert await service.send_due_reminders(DUE + timedelta(seconds=30)) == 0
    assert len(notifier.delivered) == 2


async def test_no_adapter_for_the_platform_is_not_a_delivery(
    repo: Repository, settings: Settings
) -> None:
    service = make_service(repo, settings, MultiNotifier())  # nothing registered
    await lecture_only(service)
    assert await service.send_due_reminders(DUE) == 0
    assert await repo.sent_reminders(after=DUE, until=DUE + timedelta(hours=1)) == set()


async def test_query_count_follows_distinct_reminder_settings_not_chats(
    repo: Repository, settings: Settings, statements: list[str]
) -> None:
    service = make_service(repo, settings, FlakyNotifier())
    quiet = warsaw(2026, 10, 12, 6, 0)
    await service.set_feed(ChatRef("telegram", "1"), "demo")
    await service.set_reminder(ChatRef("telegram", "1"), "1440")
    for n in range(2, 12):
        await service.set_feed(ChatRef("telegram", str(n)), "demo")
    statements.clear()
    await service.send_due_reminders(quiet)
    # The chats on 15 minutes do not load a day of lessons because one chat asked for 1440.
    lesson_queries = [s for s in statements if "FROM lessons" in s]
    assert len(lesson_queries) == 2
    assert all("subscriptions.reminder_minutes" in s for s in lesson_queries)


async def test_a_discord_connect_timeout_is_retried(
    transports: tuple[BotService, FakeTelegramApi, FakeDiscordUser],
) -> None:
    service, _, dm = transports
    await lecture_only(service, user_chat(7))
    dm.errors = [aiohttp.ConnectionTimeoutError()]
    assert await service.send_due_reminders(DUE) == 0
    assert await service.send_due_reminders(DUE + timedelta(seconds=30)) == 1
    assert len(dm.sent) == 1


@pytest.mark.parametrize("field", ["last_weekly_key", "reupload_notified"])
async def test_summaries_and_notices_are_not_resent_when_recording_fails(
    repo: Repository, settings: Settings, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    notifier = FlakyNotifier()
    service = make_service(repo, settings, notifier)
    chat = ChatRef("telegram", "300")
    data = fixture_bytes("edits_before.ics")

    async def read() -> bytes:
        return data

    await service.upload_feed(chat, "plan.ics", "text/calendar", len(data), read)
    await repo.update(chat, parser_version=0)
    real = repo.update

    async def read_only_disk(target: ChatRef, **fields: Any) -> Any:
        if field in fields:
            raise OperationalError("UPDATE", {}, Exception("attempt to write a readonly database"))
        return await real(target, **fields)

    monkeypatch.setattr(repo, "update", read_only_disk)
    send = (
        service.send_weekly_summaries
        if field == "last_weekly_key"
        else service.send_reupload_notices
    )
    sunday = warsaw(2026, 10, 18, 18, 5)
    for tick in range(4):
        await send(sunday + timedelta(seconds=30 * tick))
    assert len(notifier.delivered) == 1


async def test_no_adapter_is_a_warning_without_a_traceback(
    repo: Repository, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    service = make_service(repo, settings, MultiNotifier())
    await lecture_only(service)
    with caplog.at_level(logging.WARNING, logger="plan_bot"):
        await service.send_due_reminders(DUE)
    records = [r for r in caplog.records if r.name.startswith("plan_bot")]
    assert [r.getMessage() for r in records] == ["message not delivered: no adapter for telegram"]
    assert all(r.exc_info is None for r in records)
