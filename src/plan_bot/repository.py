"""Persistence operations used by the service layer."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from plan_bot.db import LessonRow, SentReminder, Subscription
from plan_bot.domain import Lesson

_GROUP_SEP = "\x1f"


@dataclass(frozen=True, slots=True)
class ChatRef:
    """Platform-neutral address of a conversation."""

    platform: str
    chat_id: str

    def __str__(self) -> str:
        return f"{self.platform}:{self.chat_id}"


def _to_row(subscription_id: int, lesson: Lesson) -> LessonRow:
    return LessonRow(
        subscription_id=subscription_id,
        key=lesson.key,
        uid=lesson.uid,
        start=lesson.start,
        end=lesson.end,
        summary=lesson.summary,
        location=lesson.location,
        description=lesson.description,
        groups=_GROUP_SEP.join(lesson.groups),
        cancelled=lesson.cancelled,
    )


def _to_lesson(row: LessonRow) -> Lesson:
    return Lesson(
        key=row.key,
        uid=row.uid,
        start=row.start,
        end=row.end,
        summary=row.summary,
        location=row.location,
        description=row.description,
        groups=tuple(g for g in row.groups.split(_GROUP_SEP) if g),
        cancelled=row.cancelled,
    )


class Repository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def get(self, chat: ChatRef) -> Subscription | None:
        async with self._sessions() as session:
            return await self._find(session, chat)

    async def get_or_create(self, chat: ChatRef) -> Subscription:
        async with self._sessions() as session:
            found = await self._find(session, chat)
            if found is not None:
                return found
            sub = Subscription(platform=chat.platform, chat_id=chat.chat_id)
            session.add(sub)
            try:
                await session.commit()
            except IntegrityError:  # created concurrently
                await session.rollback()
                found = await self._find(session, chat)
                assert found is not None
                return found
            return sub

    async def update(self, chat: ChatRef, **fields: Any) -> Subscription:
        async with self._sessions() as session:
            sub = await self._find(session, chat)
            if sub is None:
                sub = Subscription(platform=chat.platform, chat_id=chat.chat_id)
                session.add(sub)
            for name, value in fields.items():
                if not hasattr(Subscription, name):
                    raise AttributeError(name)
                setattr(sub, name, value)
            await session.commit()
            return sub

    async def delete(self, chat: ChatRef) -> bool:
        async with self._sessions() as session:
            sub = await self._find(session, chat)
            if sub is None:
                return False
            await session.delete(sub)
            await session.commit()
            return True

    async def move(self, old: ChatRef, new: ChatRef) -> bool:
        """Re-key ``old``'s row (settings, lessons, reminders) to ``new``.

        ``False`` and nothing changed if ``old`` does not exist or ``new`` already does.
        """
        async with self._sessions() as session:
            if await self._find(session, new) is not None:
                return False
            sub = await self._find(session, old)
            if sub is None:
                return False
            sub.platform, sub.chat_id = new.platform, new.chat_id
            try:
                await session.commit()
            except IntegrityError:  # ``new`` was created concurrently
                await session.rollback()
                return False
            return True

    async def subscriptions_with_feed(self) -> list[Subscription]:
        async with self._sessions() as session:
            stmt = select(Subscription).where(Subscription.ics_url.is_not(None))
            return list((await session.scalars(stmt.order_by(Subscription.id))).all())

    async def lessons(
        self,
        subscription_id: int,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[Lesson]:
        """Stored lessons, optionally only those starting in ``[start, end]``."""
        async with self._sessions() as session:
            stmt = select(LessonRow).where(LessonRow.subscription_id == subscription_id)
            if start is not None:
                stmt = stmt.where(LessonRow.start >= start)
            if end is not None:
                stmt = stmt.where(LessonRow.start <= end)
            stmt = stmt.order_by(LessonRow.start, LessonRow.summary)
            return [_to_lesson(row) for row in (await session.scalars(stmt)).all()]

    async def lessons_by_subscription(
        self, *, after: datetime, until: datetime, reminder_minutes: int | None = None
    ) -> dict[int, list[Lesson]]:
        """Lessons starting in ``(after, until]`` of every chat (or every chat with that
        ``reminder_minutes``), in one query."""
        async with self._sessions() as session:
            stmt = select(LessonRow).where(LessonRow.start > after, LessonRow.start <= until)
            if reminder_minutes is not None:
                stmt = stmt.join(Subscription).where(
                    Subscription.reminder_minutes == reminder_minutes
                )
            stmt = stmt.order_by(LessonRow.start, LessonRow.summary)
            found: dict[int, list[Lesson]] = {}
            for row in (await session.scalars(stmt)).all():
                found.setdefault(row.subscription_id, []).append(_to_lesson(row))
            return found

    async def sent_reminders(
        self, *, after: datetime, until: datetime
    ) -> set[tuple[int, str, datetime]]:
        """``(subscription id, key, start)`` of reminders sent for classes in ``(after, until]``."""
        async with self._sessions() as session:
            stmt = select(SentReminder).where(
                SentReminder.start > after, SentReminder.start <= until
            )
            return {(r.subscription_id, r.key, r.start) for r in (await session.scalars(stmt))}

    async def replace_lessons(
        self,
        subscription_id: int,
        lessons: Iterable[Lesson],
        *,
        refreshed_at: datetime,
        window_end: datetime,
        feed_url: str | None = None,
        parser_version: int | None = None,
    ) -> bool:
        """Store a new snapshot; ``False`` (and nothing stored) if it is out of date.

        That is the case when the chat was deleted meanwhile or, with ``feed_url``,
        when it switched to another feed while this one was being downloaded.
        """
        async with self._sessions() as session:
            sub = await session.get(Subscription, subscription_id)
            if sub is None or (feed_url is not None and sub.ics_url != feed_url):
                return False
            await session.execute(
                delete(LessonRow).where(LessonRow.subscription_id == subscription_id)
            )
            session.add_all(_to_row(subscription_id, les) for les in lessons)
            sub.last_refresh_at = refreshed_at
            sub.window_end = window_end
            if parser_version is not None:
                sub.parser_version = parser_version
            sub.last_error = None
            sub.error_count = 0
            await session.commit()
            return True

    async def record_error(self, subscription_id: int, message: str, at: datetime) -> int:
        async with self._sessions() as session:
            sub = await session.get(Subscription, subscription_id)
            if sub is None:
                return 0
            sub.last_error = message[:500]
            sub.error_count += 1
            sub.last_refresh_at = at
            await session.commit()
            return sub.error_count

    async def mark_reminded(self, subscription_id: int, key: str, start: datetime) -> bool:
        """Record a delivered reminder; ``False`` if it was already recorded."""
        async with self._sessions() as session:
            session.add(SentReminder(subscription_id=subscription_id, key=key, start=start))
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return False
            return True

    async def prune_reminders(self, before: datetime) -> int:
        async with self._sessions() as session:
            result = await session.execute(delete(SentReminder).where(SentReminder.start < before))
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0)

    @staticmethod
    async def _find(session: AsyncSession, chat: ChatRef) -> Subscription | None:
        stmt = select(Subscription).where(
            Subscription.platform == chat.platform, Subscription.chat_id == chat.chat_id
        )
        return (await session.scalars(stmt)).first()
