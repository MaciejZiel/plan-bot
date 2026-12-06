"""The chat-platform-independent core of plan-bot.

Adapters translate platform events into calls on :class:`BotService` and
deliver the returned text; background jobs push messages through a
:class:`Notifier`.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Protocol

from sqlalchemy.exc import SQLAlchemyError

from plan_bot.config import Settings
from plan_bot.db import Subscription
from plan_bot.diff import Change, diff
from plan_bot.domain import GroupFilter, Lesson
from plan_bot.fetch import (
    DEMO_URL,
    UPLOAD_URL,
    FetchError,
    demo_calendar,
    normalize_url,
    redact_url,
)
from plan_bot.formatting import (
    format_changes,
    humanize,
)
from plan_bot.i18n import DEFAULT_LANG, LANGS, normalize_lang, tr
from plan_bot.ics import PARSER_VERSION, FeedTooComplex, IcsError, Window, expand
from plan_bot.repository import ChatRef, Repository
from plan_bot.timetable import (
    group_names,
    lessons_on,
    monday_of,
    next_class,
    starting_between,
    week_of,
)
from plan_bot.views import DayView, NextView, ReminderView, View, WeekView, render_text

log = logging.getLogger(__name__)

#: Consecutive refresh failures after which the chat is told about the problem.
ERROR_NOTIFY_THRESHOLD = 3
MAX_REMINDER_MINUTES = 24 * 60
#: A "class started" reminder is only sent this long after the start (a restart must
#: not replay the whole morning).
START_REMINDER_GRACE = timedelta(minutes=3)
#: Tries for one push (reminder, weekly summary, notice) that fails for a transient reason.
MAX_DELIVERY_ATTEMPTS = 3
#: Wait before the second try; it doubles before each further one.
RETRY_DELAY = timedelta(seconds=30)
#: Content types a browser or Discord may report for an exported ``.ics`` file.
UPLOAD_CONTENT_TYPES = frozenset(
    {
        "text/calendar",
        "application/ics",
        "application/x-ics",
        "text/plain",
        "application/octet-stream",
    }
)


class UserError(Exception):
    """A problem caused by user input; the message is shown verbatim."""


class BusyError(UserError):
    """Too many feeds are waiting to be expanded; the caller should try again later."""


#: How long a command may wait for its turn to expand a feed before it is told to retry.
EXPAND_QUEUE_SECONDS = 15.0
#: Parsed feeds kept for identical uploads or downloads (content hash and window).
PARSED_CACHE_ENTRIES = 8
PARSED_CACHE_SECONDS = 600.0


class NoFeedError(UserError):
    """The chat has not set a timetable yet."""


class ChatUnavailable(Exception):
    """Raised by a notifier when the chat is gone (the user blocked the bot, left, ...)."""


class NotificationsBlocked(Exception):
    """Raised by a notifier when the user can no longer be messaged but still exists.

    Example: a Discord user closed their DMs. The timetable stays; pushes are switched off.
    """


class NotDelivered(Exception):
    """Raised by a notifier for an expected failure (no adapter for the platform, say).

    Handled like any failed send, but logged as a one-line warning instead of a traceback.
    """


class MaybeDelivered(Exception):
    """Raised by a notifier when the message may already be in the chat despite the error.

    Examples: a split message failed after its first part, or the platform did not answer
    in time after the request went out. Sending again could repeat it, so it counts as sent.
    """


class Delivery(Enum):
    SENT = "sent"
    #: Not delivered, for a reason that may go away (network, platform outage); try later.
    FAILED = "failed"
    #: Failed on every try; recorded as done so that it stops.
    GAVE_UP = "gave up"
    #: The user can no longer be messaged; their pushes were switched off, the chat stays.
    BLOCKED = "blocked"
    #: The chat is gone and its data deleted (recording anything would recreate it).
    GONE = "gone"


#: Outcomes after which a push is recorded and not tried again.
SETTLED = frozenset({Delivery.SENT, Delivery.GAVE_UP, Delivery.BLOCKED})


class Retries:
    """Bounded retries with backoff for pushes that failed, keyed by what was being sent.

    Kept in memory: after a restart a failed push gets a fresh set of tries, which is fine
    because a reminder is only due for a few minutes anyway.
    """

    def __init__(
        self, attempts: int = MAX_DELIVERY_ATTEMPTS, delay: timedelta = RETRY_DELAY
    ) -> None:
        self.attempts = attempts
        self.delay = delay
        #: key -> (failed tries so far, earliest time for the next one)
        self._failed: dict[Hashable, tuple[int, datetime]] = {}

    def ready(self, key: Hashable, now: datetime) -> bool:
        state = self._failed.get(key)
        return state is None or now >= state[1]

    def failed(self, key: Hashable, now: datetime) -> bool:
        """Record a failed try; ``True`` when that was the last one."""
        tries = self._failed.get(key, (0, now))[0] + 1
        if tries >= self.attempts:
            del self._failed[key]
            return True
        self._failed[key] = (tries, now + self.delay * 2 ** (tries - 1))
        return False

    def succeeded(self, key: Hashable) -> None:
        self._failed.pop(key, None)

    def prune(self, before: datetime) -> None:
        for key in [k for k, (_, at) in self._failed.items() if at < before]:
            del self._failed[key]


class FeedSource(Protocol):
    async def fetch(self, url: str) -> bytes: ...


class Notifier(Protocol):
    async def send(self, chat: ChatRef, text: str, view: View | None = None) -> None: ...


class NullNotifier:
    async def send(self, chat: ChatRef, text: str, view: View | None = None) -> None:
        log.info("no notifier configured, dropping message for %s", chat)


def utc_now() -> datetime:
    return datetime.now(UTC)


def _on_off(raw: str | None, what: str, lang: str) -> bool:
    value = (raw or "").strip().lower()
    if value in {"on", "yes", "1", "true"}:
        return True
    if value in {"off", "no", "0", "false"}:
        return False
    raise UserError(tr(lang, "on_off_usage", what=what))


def _error_tag(exc: BaseException) -> str:
    """A short, text-free description of why a refresh failed, safe for logs."""
    cause = exc.__cause__ or exc
    return str(getattr(cause, "key", None) or type(cause).__name__)


class BotService:
    def __init__(
        self,
        repo: Repository,
        fetcher: FeedSource,
        settings: Settings,
        *,
        clock: Callable[[], datetime] = utc_now,
        notifier: Notifier | None = None,
    ) -> None:
        self.repo = repo
        self.fetcher = fetcher
        self.settings = settings
        self.tz = settings.timezone
        self.clock = clock
        self.notifier: Notifier = notifier or NullNotifier()
        self.retries = Retries()
        # The scheduler can run two reminder passes at once (its tick and the one after a
        # feed refresh). A reminder one pass is sending is skipped by the other, and one this
        # process delivered is never sent again, even if recording it in the database failed.
        self._sending: set[tuple[int, str, datetime]] = set()
        #: push key -> when it was delivered; also covers summaries and notices.
        self._delivered: dict[Hashable, datetime] = {}
        # Expanding a feed is CPU-bound: do it in a worker thread so the event loop
        # keeps answering other chats, and one at a time so feeds cannot pile up.
        self._expanding = asyncio.Lock()
        self.expand_queue_seconds = EXPAND_QUEUE_SECONDS
        #: (sha256 of the bytes, window) -> (when, lessons or the error to repeat)
        self._parsed: OrderedDict[
            tuple[bytes, datetime, datetime], tuple[float, list[Lesson] | tuple[type, str]]
        ] = OrderedDict()
        # Chat ids are numbers from a small space: a plain hash of one is easy to
        # reverse, so log pseudonyms are keyed with a secret only this bot knows.
        secret = f"{settings.telegram_token or ''}:{settings.discord_token or ''}"
        self._log_key = hashlib.sha256(b"plan-bot log pseudonym:" + secret.encode()).digest()

    # ----------------------------------------------------------------- language

    async def language(self, chat: ChatRef) -> str:
        sub = await self.repo.get(chat)
        return sub.language if sub is not None else DEFAULT_LANG

    async def adopt_language(self, chat: ChatRef, hint: str | None) -> None:
        """On first contact, start in the language of the user's app (if supported).

        Only a non-default language is stored, so a chat that merely says hello in
        English leaves nothing behind in the database.
        """
        lang = normalize_lang(hint)
        if lang not in {None, DEFAULT_LANG} and await self.repo.get(chat) is None:
            await self.repo.update(chat, language=lang)

    async def set_language(self, chat: ChatRef, raw: str | None) -> str:
        lang = (raw or "").strip().lower()
        if lang not in LANGS:
            raise UserError(tr(await self.language(chat), "lang_usage"))
        await self.repo.update(chat, language=lang)
        return tr(lang, "lang_set")

    async def has_feed(self, chat: ChatRef) -> bool:
        sub = await self.repo.get(chat)
        return sub is not None and sub.ics_url is not None

    # ------------------------------------------------------------------ commands

    async def set_feed(self, chat: ChatRef, raw_url: str | None) -> str:
        lang = await self.language(chat)
        if not raw_url or not raw_url.strip():
            raise UserError(tr(lang, "subscribe_usage"))
        try:
            url = normalize_url(raw_url, any_port=self.settings.allow_private_urls)
        except FetchError as exc:
            raise UserError(exc.localized(lang)) from exc
        now = self.clock()
        lessons = await self._download(url, now, lang)
        sub = await self.repo.update(chat, ics_url=url)
        await self._store(sub, lessons, now)
        lines = self._saved_lines(
            sub, lessons, now, tr(lang, "saved", where=self._where(url, lang))
        )
        if url == DEMO_URL:
            lines.append(tr(lang, "saved_demo"))
        return "\n".join(lines)

    async def upload_feed(
        self,
        chat: ChatRef,
        filename: str,
        content_type: str | None,
        size: int,
        read: Callable[[], Awaitable[bytes]],
    ) -> str:
        """Use an uploaded ``.ics`` file as the chat's timetable (replacing any earlier one).

        ``size`` is checked before ``read`` is called, so an oversized attachment is
        never downloaded. Uploaded calendars are never refreshed: only a new upload
        updates them, and that upload is compared with the previous one to report changes.
        """
        lang = await self.language(chat)
        limit = self.settings.max_ics_bytes
        if size > limit:
            raise UserError(tr(lang, "upload_too_large", mb=limit // 1_000_000))
        kind = (content_type or "").split(";", 1)[0].strip().lower()
        if not filename.lower().endswith(".ics") or (kind and kind not in UPLOAD_CONTENT_TYPES):
            raise UserError(tr(lang, "upload_bad_type"))
        data = await read()
        if len(data) > limit:
            raise UserError(tr(lang, "upload_too_large", mb=limit // 1_000_000))
        now = self.clock()
        lessons = await self._expand(data, now, lang, not_ics_key="upload_not_ics")
        previous = await self.repo.get(chat)
        reparsed = previous is not None and previous.parser_version < PARSER_VERSION
        old = (
            await self.repo.lessons(previous.id)
            if previous is not None and previous.ics_url == UPLOAD_URL
            else []
        )
        sub = await self.repo.update(chat, ics_url=UPLOAD_URL)
        window_end = await self._store(sub, lessons, now)
        lines = self._saved_lines(
            sub, lessons, now, tr(lang, "saved", where=tr(lang, "feed_upload"))
        )
        if old and reparsed:
            lines.append(tr(lang, "upload_reparsed"))
        elif old and window_end is not None:
            until = min(window_end, now + timedelta(days=self.settings.change_horizon_days))
            changes = [
                c
                for c in diff(old, lessons, since=now, until=until)
                if c.lesson.matches(self._filter(sub))
            ]
            lines.append(
                format_changes(changes, self.tz, lang) if changes else tr(lang, "upload_same")
            )
        lines.append(tr(lang, "saved_upload_hint"))
        return "\n".join(lines)

    def _saved_lines(
        self, sub: Subscription, lessons: list[Lesson], now: datetime, saved: str
    ) -> list[str]:
        lang = sub.language
        upcoming = [les for les in lessons if les.start >= now and not les.cancelled]
        groups = group_names(lessons)
        lines = [saved, tr(lang, "upcoming", n=len(upcoming))]
        if len(groups) > 1:  # a single tag cannot tell anyone's classes apart
            lines.append(tr(lang, "groups_found", groups=", ".join(groups)))
            lines.append(tr(lang, "filter_hint", example=",".join(groups[:2])))
        if sub.reminder_minutes or sub.remind_on_start:
            lines.append(self._reminder_description(sub, lang))
        return lines

    async def today_view(self, chat: ChatRef) -> DayView:
        return await self._day_view(chat, 0, "title.today")

    async def tomorrow_view(self, chat: ChatRef) -> DayView:
        return await self._day_view(chat, 1, "title.tomorrow")

    async def _day_view(self, chat: ChatRef, offset: int, title_key: str) -> DayView:
        sub, lessons = await self._load(chat)
        now = self.clock()
        day = now.astimezone(self.tz).date() + timedelta(days=offset)
        selected = lessons_on(lessons, day, self.tz, self._filter(sub))
        title = tr(sub.language, title_key)
        return DayView(title, day, tuple(selected), sub.language, self.tz, now, self._warning(sub))

    async def next_view(self, chat: ChatRef) -> NextView:
        sub, lessons = await self._load(chat)
        now = self.clock()
        info = next_class(lessons, now, self._filter(sub))
        return NextView(info, sub.language, self.tz, now, self._warning(sub))

    async def week_view(self, chat: ChatRef, which: str | None = None) -> WeekView:
        sub, lessons = await self._load(chat)
        lang = sub.language
        choice = (which or "").strip().lower()
        if choice not in {"", "this", "next"}:
            raise UserError(tr(lang, "week_usage"))
        now = self.clock()
        monday = monday_of(now.astimezone(self.tz).date())
        title = tr(lang, "title.week")
        if choice == "next":
            monday += timedelta(days=7)
            title = tr(lang, "title.next_week")
        days = week_of(lessons, monday, self.tz, self._filter(sub))
        return WeekView(title, days, lang, self.tz, now, self._warning(sub))

    async def today(self, chat: ChatRef) -> str:
        return render_text(await self.today_view(chat))

    async def tomorrow(self, chat: ChatRef) -> str:
        return render_text(await self.tomorrow_view(chat))

    async def next(self, chat: ChatRef) -> str:
        return render_text(await self.next_view(chat))

    async def week(self, chat: ChatRef, which: str | None = None) -> str:
        return render_text(await self.week_view(chat, which))

    async def groups(self, chat: ChatRef) -> str:
        sub, lessons = await self._load(chat)
        lang = sub.language
        names = group_names(lessons)
        current = self._filter(sub)
        if len(names) == 1:
            first = tr(lang, "groups_single", group=names[0])
        else:
            first = (
                tr(lang, "groups_list", groups=", ".join(names))
                if names
                else tr(lang, "groups_none")
            )
        lines = [first]
        lines.append(
            tr(lang, "filter_current", f=sub.group_filter) if current else tr(lang, "filter_none")
        )
        return "\n".join(lines)

    async def set_filter(self, chat: ChatRef, raw: str | None) -> str:
        lang = await self.language(chat)
        value = (raw or "").strip()
        if not value:
            raise UserError(tr(lang, "filter_usage"))
        if value.lower() in {"off", "none", "clear", "all"}:
            await self.repo.update(chat, group_filter="")
            return tr(lang, "filter_removed")
        cleaned = GroupFilter.clean(value)
        parsed = GroupFilter.parse(cleaned)
        sub = await self.repo.update(chat, group_filter=cleaned)
        names = group_names(await self.repo.lessons(sub.id))
        known = {g.casefold() for g in names}
        unknown = sorted(parsed.tokens - known)
        reply = tr(lang, "filter_set", f=cleaned)
        if len(known) == 1:
            reply += "\n" + tr(lang, "groups_single", group=names[0])
        elif known and unknown:
            reply += "\n" + tr(lang, "filter_unknown", x=", ".join(unknown))
        return reply

    async def set_reminder(self, chat: ChatRef, raw: str | None) -> str:
        lang = await self.language(chat)
        value = (raw or "").strip().lower()
        if value in {"list", "status"}:
            return self._reminder_description(await self.repo.get(chat), lang)
        if value in {"off", "0", "no"}:
            await self.repo.update(chat, reminder_minutes=0, remind_on_start=False)
            return tr(lang, "remind_off")
        if value == "start" or value.startswith("start "):
            enabled = _on_off(value.removeprefix("start"), "remind start", lang)
            await self.repo.update(chat, remind_on_start=enabled)
            return self._reminder_description(await self.repo.get(chat), lang)
        try:
            minutes = int(value.removesuffix("min").strip())
        except ValueError as exc:
            raise UserError(tr(lang, "remind_usage")) from exc
        if not 1 <= minutes <= MAX_REMINDER_MINUTES:
            raise UserError(tr(lang, "remind_range", max=MAX_REMINDER_MINUTES))
        await self.repo.update(chat, reminder_minutes=minutes)
        return self._reminder_description(await self.repo.get(chat), lang)

    @staticmethod
    def _reminder_description(sub: Subscription | None, lang: str) -> str:
        """What reminders the chat gets, in a sentence (also the answer to ``/remind``)."""
        minutes = sub.reminder_minutes if sub is not None else 0
        at_start = sub.remind_on_start if sub is not None else False
        delta = humanize(timedelta(minutes=minutes), lang)
        if minutes and at_start:
            return tr(lang, "remind_both", delta=delta)
        if minutes:
            return tr(lang, "remind_current", delta=delta)
        if at_start:
            return tr(lang, "remind_start_only")
        return tr(lang, "remind_off")

    async def set_changes(self, chat: ChatRef, raw: str | None) -> str:
        lang = await self.language(chat)
        enabled = _on_off(raw, "changes", lang)
        await self.repo.update(chat, notify_changes=enabled)
        return tr(lang, "changes_on" if enabled else "changes_off")

    async def set_summary(self, chat: ChatRef, raw: str | None) -> str:
        lang = await self.language(chat)
        enabled = _on_off(raw, "summary", lang)
        await self.repo.update(chat, weekly_summary=enabled)
        return tr(lang, "summary_on" if enabled else "summary_off")

    async def status(self, chat: ChatRef) -> str:
        sub = await self.repo.get(chat)
        lang = sub.language if sub is not None else DEFAULT_LANG
        if sub is None or sub.ics_url is None:
            raise NoFeedError(tr(lang, "no_feed"))
        lessons = await self.repo.lessons(sub.id)
        parts = []
        if sub.reminder_minutes:
            parts.append(tr(lang, "status_remind_min", n=sub.reminder_minutes))
        if sub.remind_on_start:
            parts.append(tr(lang, "status_remind_start"))
        remind = " + ".join(parts) or tr(lang, "off")
        lines = [
            tr(lang, "status_feed", where=self._where(sub.ics_url, lang, sub.last_refresh_at)),
            tr(lang, "status_classes", n=len(lessons)),
            tr(lang, "status_filter", f=sub.group_filter or tr(lang, "status_none")),
            tr(lang, "status_remind", v=remind),
            tr(lang, "status_changes", v=tr(lang, "on" if sub.notify_changes else "off")),
            tr(lang, "status_summary", v=tr(lang, "on" if sub.weekly_summary else "off")),
            tr(lang, "status_lang", v=sub.language),
        ]
        if sub.ics_url == UPLOAD_URL:
            lines.append(tr(lang, "upload_status_hint"))
        elif sub.last_refresh_at is not None:
            ago = humanize(self.clock() - sub.last_refresh_at, lang)
            lines.append(tr(lang, "status_refresh", ago=ago))
        if sub.last_error:
            lines.append(tr(lang, "status_error", e=sub.last_error))
        return "\n".join(lines)

    async def refresh(self, chat: ChatRef) -> str:
        sub = await self.repo.get(chat)
        lang = sub.language if sub is not None else DEFAULT_LANG
        if sub is None or sub.ics_url is None:
            raise NoFeedError(tr(lang, "no_feed"))
        if sub.ics_url == UPLOAD_URL:
            raise UserError(tr(lang, "refresh_uploaded"))
        was_stale = sub.parser_version < PARSER_VERSION
        changes = await self.refresh_subscription(sub, self.clock(), notify=False)
        if was_stale:  # the snapshot was re-read, not compared: say so instead of "no changes"
            return tr(lang, "refreshed_reparsed")
        relevant = [c for c in changes if c.lesson.matches(self._filter(sub))]
        if not relevant:
            return tr(lang, "refreshed_same")
        return format_changes(relevant, self.tz, lang)

    async def forget(self, chat: ChatRef) -> str:
        lang = await self.language(chat)
        if await self.repo.delete(chat):
            return tr(lang, "forgotten")
        return tr(lang, "nothing_stored")

    # ---------------------------------------------------------- background jobs

    async def refresh_due(self, now: datetime) -> int:
        """Refresh every feed whose refresh interval has elapsed; returns the count."""
        refreshed = 0
        base = timedelta(minutes=self.settings.refresh_minutes)
        for sub in await self.repo.subscriptions_with_feed():
            if sub.ics_url == UPLOAD_URL:  # nothing to refetch; only a new upload updates it
                continue
            backoff = base * min(2**sub.error_count, 16)
            if sub.last_refresh_at is not None and now - sub.last_refresh_at < backoff:
                continue
            refreshed += 1
            try:
                await self.refresh_subscription(sub, now, notify=True)
            except BusyError:
                # Nothing is wrong with the feed; it is retried on the next pass.
                log.info("feed refresh postponed, expansion queue is full")
            except UserError as exc:
                count = await self.repo.record_error(sub.id, str(exc), now)
                log.warning(
                    "feed refresh failed",
                    extra={
                        "platform": sub.platform,
                        "chat": self._chat_tag(sub),
                        "error": _error_tag(exc),
                    },
                )
                if count == ERROR_NOTIFY_THRESHOLD:
                    await self._notify(
                        sub, tr(sub.language, "refresh_failing", count=count, error=exc)
                    )
            except Exception:  # one broken feed or chat must not stop the others
                log.exception("feed refresh crashed", extra={"chat": self._chat_tag(sub)})
        return refreshed

    async def refresh_subscription(
        self, sub: Subscription, now: datetime, *, notify: bool
    ) -> list[Change]:
        assert sub.ics_url is not None
        old = await self.repo.lessons(sub.id)
        new = await self._download(sub.ics_url, now, sub.language)
        window_end = await self._store(sub, new, now)
        if window_end is None:  # forgotten or switched to another feed meanwhile
            return []
        until = min(
            window_end,
            sub.window_end or window_end,
            now + timedelta(days=self.settings.change_horizon_days),
        )
        # A snapshot parsed by an older parser differs for reasons that are not the
        # timetable's doing, so the first refresh after an upgrade is a silent re-import.
        stale = sub.parser_version < PARSER_VERSION
        changes = diff(old, new, since=now, until=until) if old and not stale else []
        if notify and changes and sub.notify_changes and sub.ics_url != DEMO_URL:
            relevant = [c for c in changes if c.lesson.matches(self._filter(sub))]
            if relevant:
                await self._notify(sub, format_changes(relevant, self.tz, sub.language))
        return changes

    async def send_due_reminders(self, now: datetime) -> int:
        """Send the reminder before each class and the one when it starts, once each.

        A reminder is recorded only once it was delivered; a failed one is tried again on
        later ticks (see :class:`Retries`) while the class is still ahead.
        """
        subs = [
            s
            for s in await self.repo.subscriptions_with_feed()
            if s.reminder_minutes or s.remind_on_start
        ]
        since = now - START_REMINDER_GRACE
        upcoming: dict[int, list[Lesson]] = {}
        # One query per distinct lead time, so a single "/remind 1440" does not make every
        # chat load a day of lessons on every tick.
        for minutes in sorted({sub.reminder_minutes for sub in subs}):
            upcoming.update(
                await self.repo.lessons_by_subscription(
                    after=since, until=now + timedelta(minutes=minutes), reminder_minutes=minutes
                )
            )
        due = {sub.id: self._due_reminders(sub, upcoming.get(sub.id, []), now) for sub in subs}
        if not any(due.values()):
            return 0
        latest = max(lesson.start for items in due.values() for _, lesson, _ in items)
        done = await self.repo.sent_reminders(after=since, until=latest)
        sent = 0
        for sub in subs:
            for key, lesson, at_start in due[sub.id]:
                ident = (sub.id, key, lesson.start)
                if (
                    ident in done
                    or ident in self._delivered
                    or ident in self._sending
                    or not self.retries.ready(ident, now)
                ):
                    continue
                view = ReminderView(lesson, sub.language, self.tz, now, at_start=at_start)
                self._sending.add(ident)
                try:
                    outcome = await self._push(ident, sub, render_text(view), now, view)
                    if outcome in SETTLED:
                        self._delivered[ident] = now
                finally:
                    self._sending.discard(ident)
                if outcome in SETTLED:
                    await self._record(sub, self.repo.mark_reminded(*ident))
                if outcome is not Delivery.SENT:
                    break  # the chat is gone or unreachable now: its other reminders wait
                sent += 1
        return sent

    async def _record(self, sub: Subscription, write: Awaitable[object]) -> None:
        """Store that a push went out; a failure is logged, ``_delivered`` stops a repeat."""
        try:
            await write
        except SQLAlchemyError:
            log.exception("could not record a sent message", extra={"chat": self._chat_tag(sub)})

    def _due_reminders(
        self, sub: Subscription, lessons: list[Lesson], now: datetime
    ) -> list[tuple[str, Lesson, bool]]:
        due: list[tuple[str, Lesson, bool]] = []
        if sub.reminder_minutes:
            horizon = now + timedelta(minutes=sub.reminder_minutes)
            for lesson in starting_between(lessons, now, horizon, self._filter(sub)):
                due.append((lesson.key, lesson, False))
        if sub.remind_on_start:
            since = now - START_REMINDER_GRACE
            for lesson in starting_between(lessons, since, now, self._filter(sub)):
                # A separate key, so the reminder before the class is not this one.
                due.append((f"{lesson.key[:500]}#start", lesson, True))
        return due

    async def send_weekly_summaries(self, now: datetime) -> int:
        local = now.astimezone(self.tz)
        if (
            local.weekday() != self.settings.summary_weekday
            or local.hour < self.settings.summary_hour
        ):
            return 0
        monday = monday_of(local.date()) + timedelta(days=7)
        year, week, _ = monday.isocalendar()
        key = f"{year}-W{week:02d}"
        sent = 0
        for sub in await self.repo.subscriptions_with_feed():
            ident = ("weekly", sub.id, key)
            if not sub.weekly_summary or sub.last_weekly_key == key:
                continue
            if ident in self._delivered or not self.retries.ready(ident, now):
                continue
            lessons = await self.repo.lessons(sub.id)
            days = week_of(lessons, monday, self.tz, self._filter(sub))
            title = tr(sub.language, "title.coming_week")
            summary = WeekView(title, days, sub.language, self.tz, now)
            outcome = await self._push(ident, sub, render_text(summary), now, summary)
            if outcome in SETTLED:
                self._delivered[ident] = now
                chat = ChatRef(sub.platform, sub.chat_id)
                await self._record(sub, self.repo.update(chat, last_weekly_key=key))
            sent += outcome is Delivery.SENT
        return sent

    async def send_reupload_notices(self, now: datetime) -> int:
        """Tell each chat with a stale uploaded file to upload it again, once.

        An uploaded file is never refreshed, so its times stay as an older parser read
        them until the user uploads it again.
        """
        sent = 0
        for sub in await self.repo.subscriptions_with_feed():
            if not self._stale_upload(sub) or sub.reupload_notified >= PARSER_VERSION:
                continue
            ident = ("reupload", sub.id, PARSER_VERSION)
            if ident in self._delivered or not self.retries.ready(ident, now):
                continue
            outcome = await self._push(ident, sub, tr(sub.language, "upload_stale_notice"), now)
            if outcome in SETTLED:
                self._delivered[ident] = now
                chat = ChatRef(sub.platform, sub.chat_id)
                await self._record(sub, self.repo.update(chat, reupload_notified=PARSER_VERSION))
            sent += outcome is Delivery.SENT
        return sent

    async def prune(self, now: datetime) -> int:
        self.retries.prune(now - timedelta(days=1))
        cutoff = now - timedelta(days=8)  # longer than a weekly summary stays due
        self._delivered = {k: at for k, at in self._delivered.items() if at >= cutoff}
        return await self.repo.prune_reminders(now - timedelta(days=2))

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _stale_upload(sub: Subscription) -> bool:
        return sub.ics_url == UPLOAD_URL and sub.parser_version < PARSER_VERSION

    def _warning(self, sub: Subscription) -> str:
        return tr(sub.language, "upload_stale_warning") if self._stale_upload(sub) else ""

    def _window(self, now: datetime) -> Window:
        # Keep the past week too, so "/week" still shows Monday on a Friday.
        return Window(now - timedelta(days=8), now + timedelta(days=self.settings.horizon_days))

    def _where(self, url: str, lang: str, at: datetime | None = None) -> str:
        if url == DEMO_URL:
            return tr(lang, "feed_demo")
        if url == UPLOAD_URL:
            if at is None:
                return tr(lang, "feed_upload")
            return tr(lang, "feed_upload_on", date=at.astimezone(self.tz).date().isoformat())
        return redact_url(url)

    async def _download(self, url: str, now: datetime, lang: str) -> list[Lesson]:
        try:
            if url == DEMO_URL:
                data = demo_calendar(now.astimezone(self.tz).date())
            else:
                data = await self.fetcher.fetch(url)
            return await self._expand(data, now, lang)
        except FetchError as exc:
            raise UserError(tr(lang, "download_failed", error=exc.localized(lang))) from exc
        except FeedTooComplex as exc:
            raise UserError(tr(lang, "too_complex")) from exc
        except IcsError as exc:
            raise UserError(tr(lang, "not_ics", error=exc)) from exc

    async def _expand(
        self, data: bytes, now: datetime, lang: str, *, not_ics_key: str = "not_ics"
    ) -> list[Lesson]:
        window = self._window(now)
        # Truncated to the hour so a feed asked for again a minute later is a hit.
        key = (
            hashlib.sha256(data).digest(),
            window.start.replace(minute=0, second=0, microsecond=0),
            window.end.replace(minute=0, second=0, microsecond=0),
        )
        try:
            return await self._expand_cached(key, data, window)
        except BusyError:
            raise BusyError(tr(lang, "busy")) from None
        except FeedTooComplex as exc:
            raise UserError(tr(lang, "too_complex")) from exc
        except IcsError as exc:
            raise UserError(tr(lang, not_ics_key, error=exc)) from exc

    async def _expand_cached(
        self, key: tuple[bytes, datetime, datetime], data: bytes, window: Window
    ) -> list[Lesson]:
        """Expand ``data``, reusing the result for identical content (failures included)."""
        hit = self._parsed.get(key)
        if hit is not None and time.monotonic() - hit[0] < PARSED_CACHE_SECONDS:
            self._parsed.move_to_end(key)
            outcome = hit[1]
            if isinstance(outcome, tuple):
                raise outcome[0](outcome[1])
            return list(outcome)
        try:
            await asyncio.wait_for(self._expanding.acquire(), self.expand_queue_seconds)
        except TimeoutError:
            raise BusyError from None
        try:
            lessons = await asyncio.to_thread(expand, data, window, self.tz)
        except IcsError as exc:
            self._remember_parsed(key, (type(exc), str(exc)))
            raise
        finally:
            self._expanding.release()
        self._remember_parsed(key, lessons)
        return list(lessons)

    def _remember_parsed(
        self, key: tuple[bytes, datetime, datetime], outcome: list[Lesson] | tuple[type, str]
    ) -> None:
        self._parsed[key] = (time.monotonic(), outcome)
        self._parsed.move_to_end(key)
        while len(self._parsed) > PARSED_CACHE_ENTRIES:
            self._parsed.popitem(last=False)

    async def _store(
        self, sub: Subscription, lessons: list[Lesson], now: datetime
    ) -> datetime | None:
        """Save the snapshot; ``None`` if the chat changed its feed or was deleted meanwhile."""
        window = self._window(now)
        stored = await self.repo.replace_lessons(
            sub.id,
            lessons,
            refreshed_at=now,
            window_end=window.end,
            feed_url=sub.ics_url,
            parser_version=PARSER_VERSION,
        )
        return window.end if stored else None

    async def _load(self, chat: ChatRef) -> tuple[Subscription, list[Lesson]]:
        sub = await self.repo.get(chat)
        if sub is None or sub.ics_url is None:
            lang = sub.language if sub is not None else DEFAULT_LANG
            raise NoFeedError(tr(lang, "no_feed"))
        return sub, await self.repo.lessons(sub.id)

    @staticmethod
    def _filter(sub: Subscription) -> GroupFilter:
        return GroupFilter.parse(sub.group_filter)

    async def adopt_chat(self, old: ChatRef, new: ChatRef) -> bool:
        """Move an older row to the chat's current key (e.g. a Discord DM channel to its user)."""
        tags = {"chat": self._chat_tag(new), "previous": self._chat_tag(old)}
        if await self.repo.move(old, new):
            log.info("chat re-keyed", extra=tags)
            return True
        # Both exist: the user already set things up again under the new key. Keeping
        # the old row would deliver every reminder twice.
        if await self.repo.get(new) is not None and await self.repo.delete(old):
            log.info("duplicate chat row dropped", extra=tags)
        return False

    async def chat_gone(self, chat: ChatRef) -> None:
        """The user blocked the bot or left: stop working for nobody and drop their data."""
        log.info("chat unavailable, deleting its data", extra={"chat": self._chat_tag(chat)})
        await self.repo.delete(chat)

    def _chat_tag(self, sub: Subscription | ChatRef) -> str:
        """Short stable pseudonym for logs, so chat ids are not written to disk."""
        message = f"{sub.platform}:{sub.chat_id}".encode()
        return hmac.new(self._log_key, message, hashlib.sha256).hexdigest()[:12]

    async def _push(
        self,
        ident: Hashable,
        sub: Subscription,
        text: str,
        now: datetime,
        view: View | None = None,
    ) -> Delivery:
        """Send a scheduled push, counting a failure against its retries (see :class:`Retries`)."""
        outcome = await self._notify(sub, text, view)
        if outcome is Delivery.FAILED:
            if not self.retries.failed(ident, now):
                return Delivery.FAILED
            log.warning("giving up on a message", extra={"chat": self._chat_tag(sub)})
            return Delivery.GAVE_UP
        self.retries.succeeded(ident)
        return outcome

    async def _notify(self, sub: Subscription, text: str, view: View | None = None) -> Delivery:
        """Send ``text`` once and say how it went.

        A chat that is gone has its data deleted; a user who can no longer be messaged
        keeps the timetable but loses all pushes (reminders, change alerts, summaries).
        """
        chat = ChatRef(sub.platform, sub.chat_id)
        try:
            if view is None:
                await self.notifier.send(chat, text)
            else:
                await self.notifier.send(chat, text, view)
        except ChatUnavailable:
            await self.chat_gone(chat)
            return Delivery.GONE
        except NotificationsBlocked:
            log.info("notifications blocked, disabling them", extra={"chat": self._chat_tag(sub)})
            await self.repo.update(
                chat,
                reminder_minutes=0,
                remind_on_start=False,
                notify_changes=False,
                weekly_summary=False,
            )
            return Delivery.BLOCKED
        except NotDelivered as exc:
            log.warning("message not delivered: %s", exc)
            return Delivery.FAILED
        except MaybeDelivered:
            # The user has the start of the message; repeating it would be worse.
            log.warning("message delivered only in part", extra={"chat": self._chat_tag(sub)})
        except Exception:  # one broken chat must not stop the job for everybody
            log.exception("failed to deliver a message", extra={"chat": self._chat_tag(sub)})
            return Delivery.FAILED
        return Delivery.SENT


__all__ = [
    "DEMO_URL",
    "UPLOAD_URL",
    "BotService",
    "ChatUnavailable",
    "FeedSource",
    "MaybeDelivered",
    "NoFeedError",
    "NotDelivered",
    "NotificationsBlocked",
    "Notifier",
    "UserError",
    "utc_now",
]
