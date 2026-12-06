from __future__ import annotations

import io
import os
import time
from pathlib import Path

import pytest

from plan_bot.__main__ import build_parser, main
from plan_bot.app import shifted_clock
from plan_bot.config import Settings
from plan_bot.console import ConsoleNotifier, run_console
from plan_bot.repository import ChatRef
from plan_bot.service import utc_now
from tests.conftest import warsaw


async def test_console_session(settings: Settings) -> None:
    stdin = io.StringIO("/demo\n\n/today\nhello\n")
    stdout = io.StringIO()
    await run_console(settings, start_at=warsaw(2026, 10, 12, 7), stdin=stdin, stdout=stdout)
    out = stdout.getvalue()
    assert "Timetable saved" in out
    assert "Today · Monday, 12 Oct" in out
    assert "Commands start with '/'" in out
    assert out.endswith("Bye.\n")


async def test_console_notifier() -> None:
    out = io.StringIO()
    await ConsoleNotifier(out).send(ChatRef("console", "local"), "hi")
    assert "[notification]\nhi" in out.getvalue()


def test_shifted_clock() -> None:
    assert shifted_clock(None) is utc_now
    clock = shifted_clock(warsaw(2030, 1, 1))
    assert abs((clock() - warsaw(2030, 1, 1)).total_seconds()) < 5


def test_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    args = build_parser().parse_args(["console", "--at", "2026-10-12T08:00"])
    assert args.at == warsaw(2026, 10, 12, 8)

    seen: dict[str, object] = {}

    async def fake_console(settings: Settings, *, start_at: object = None) -> None:
        seen["start_at"] = start_at

    monkeypatch.setattr("plan_bot.console.run_console", fake_console)
    assert main(["console"]) == 0
    assert seen == {"start_at": None}

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    assert main([]) == 1
    assert "TELEGRAM_BOT_TOKEN" in capsys.readouterr().out

    upgraded: list[str] = []
    monkeypatch.setattr("plan_bot.db.upgrade", upgraded.append)
    assert main(["migrate"]) == 0
    assert len(upgraded) == 1

    monkeypatch.setenv("PLAN_BOT_TIMEZONE", "Nowhere/Land")
    assert main(["console"]) == 2
    assert "configuration error" in capsys.readouterr().out


def test_healthcheck_reads_the_heartbeat_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    heartbeat = tmp_path / "heartbeat"
    monkeypatch.setenv("PLAN_BOT_HEARTBEAT_FILE", str(heartbeat))
    monkeypatch.setenv("PLAN_BOT_TICK_SECONDS", "30")
    assert main(["healthcheck"]) == 1  # the scheduler has not ticked yet
    heartbeat.touch()
    assert main(["healthcheck"]) == 0
    two_minutes_ago = time.time() - 121
    os.utime(heartbeat, (two_minutes_ago, two_minutes_ago))
    assert main(["healthcheck"]) == 1
    assert "no scheduler tick for 121 s" in capsys.readouterr().out


def test_healthcheck_needs_a_heartbeat_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("PLAN_BOT_HEARTBEAT_FILE", raising=False)
    assert main(["healthcheck"]) == 1  # Docker reserves exit code 2
    assert "PLAN_BOT_HEARTBEAT_FILE" in capsys.readouterr().out


def test_healthcheck_reports_a_config_error_as_unhealthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PLAN_BOT_TIMEZONE", "Nowhere/Land")
    assert main(["healthcheck"]) == 1
