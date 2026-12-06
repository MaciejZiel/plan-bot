# How plan-bot is built

One platform-independent core (`service.py`) does the work. The Discord and Telegram adapters
turn chat events into calls to it and render the answers: embeds on Discord, text on Telegram
and in the console.

```mermaid
flowchart LR
    subgraph Chat platforms
        TG[Telegram Bot API<br/>long polling]
        DC[Discord gateway<br/>slash commands · DMs · mentions]
        CLI[Console<br/>plan-bot console]
    end
    subgraph plan_bot
        TA[adapters/telegram.py]
        DA[adapters/discord.py<br/>discord_render.py embeds]
        R[commands.py<br/>CommandRouter]
        S[service.py<br/>BotService]
        SCH[scheduler.py<br/>asyncio tick]
        F[fetch.py<br/>size/timeout/SSRF guard]
        I[ics.py<br/>RRULE · EXDATE · RECURRENCE-ID · DST]
        D[diff.py<br/>change detection]
        T[timetable.py + formatting.py<br/>views.py · intent.py]
        REPO[repository.py]
    end
    DB[(SQLite / PostgreSQL<br/>SQLAlchemy 2 + Alembic)]
    ICS[(ICS feed URL<br/>provided by the user)]

    TG <--> TA
    DC <--> DA
    CLI <--> R
    TA --> R
    DA --> R
    R --> S
    SCH --> S
    S --> F --> ICS
    S --> I
    S --> D
    S --> T
    S --> REPO --> DB
    S -. notifications .-> TA
    S -. notifications .-> DA
```

Each refresh downloads the feed, expands it into concrete lesson occurrences for a rolling window
(the past 8 days plus the next 150), compares the result with the stored snapshot, replaces the
snapshot and sends a change alert to the chat when needed. Reminders and summaries are read from
the snapshot, so they keep working while the university server is down.

## Decisions

- **One core, thin adapters.** `BotService` returns structured views (rendered to plain text by
  default, to embeds by the Discord adapter) and pushes notifications through a `Notifier`
  protocol. Adding a platform means writing one adapter, and the console mode is just another
  adapter.
- **Free text without a model.** `intent.py` normalises a message (lower case, no diacritics) and
  matches keyword stems with a one-typo tolerance. It is deterministic, free, runs offline and is
  covered by a PL/EN table test.
- **Own Telegram client instead of a framework.** python-telegram-bot is LGPL-3.0, and aiogram
  depends on certifi (MPL-2.0). The project only accepts permissive licenses, and the bot needs
  just four Bot API methods, so it uses a small client (about 260 lines including the
  adapter) on top of aiohttp.
- **Recurrence with `python-dateutil`, not `recurring-ical-events`.** The latter is LGPL. Series
  with a `TZID` (or floating times) are expanded in the event's local wall-clock time, so a class
  at 08:30 stays at 08:30 across DST switches; a series written in UTC repeats at the same UTC
  time, as the feed says. Times in the spring-forward gap are shifted the way calendar apps do it, and
  ambiguous autumn times use the first occurrence. `EXDATE` and `RECURRENCE-ID` are matched as
  UTC instants; a date-only `EXDATE` cancels every occurrence on that local date.
- **Stable occurrence keys.** `UID@original-start-UTC` keeps an occurrence's identity when it is
  moved or re-roomed. For exporters that create new UIDs on every export, unmatched
  removed/added pairs with the same title on the same day are treated as one moved class.
- **Own asyncio scheduler instead of APScheduler.** All state (last refresh, sent reminders, last
  weekly summary) lives in the database, so one periodic tick is enough and restarts are
  harmless. A reminder is recorded (primary key: chat, occurrence, start) only after the platform
  accepted it; failed sends are retried a bounded number of times, kept in memory. The two
  reminder passes that can overlap (the tick's and the one after a refresh) skip what the other
  is sending instead of waiting for each other. The pass reads lessons with one query per
  distinct reminder lead time and the sent markers with one more, not two queries per chat.
- **Defensive fetching.** Only `http(s)`/`webcal` links without credentials are accepted. The
  fetcher enforces a size cap and one timeout for the whole download (redirects included),
  follows at most five redirects (each hop re-validated), and refuses loopback, private,
  link-local, CGNAT, multicast and reserved addresses, including IPv6 forms that embed one
  (IPv4-mapped, NAT64). Host names are checked inside the connector's resolver, so the validated
  address is the one that is connected to and DNS rebinding does not help. Feeds that keep
  failing are retried with exponential back-off, and the chat hears about it once, after the
  third failure.
- **Bounded expansion.** Recurrence rules repeating hourly or faster are ignored, a rule may
  generate at most 50,000 occurrences (counting those before the window), a feed at most 20,000
  lessons in the window (checked as lessons are produced), at most 2,000 `RDATE` and 2,000 `EXDATE`
  values per event, and expanding one feed may take at most 10 s (the clock is checked in every
  loop over the feed). Rules are cut off at the end of the window and rules for days that do not
  exist (30 February) are skipped. Expansion runs in a worker thread, one feed at a time. Identical
  content (SHA-256) is parsed once and the result, success or failure, is reused for ten minutes;
  a command that waits more than 15 s for its turn answers "busy" instead of hanging.
- **Timezone-correct storage.** All datetimes are aware. The database stores UTC through a
  custom `TypeDecorator`, so SQLite and PostgreSQL behave the same.
- **No brand-new releases.** `[tool.uv] exclude-newer` stops the resolver at a fixed date that I
  move forward on purpose, and every component is listed with its license in
  [`3rdparty_licenses.md`](../3rdparty_licenses.md). That policy is also why mypy stays at 1.15.0:
  later releases depend on pathspec (MPL-2.0).

## What the tests cover

All tests use fictional fixtures (`tests/fixtures/*.ics` and the bundled sample) and SQLite in a
temporary directory; nothing talks to Discord or Telegram.

- weekly, interval and daily rules, `EXDATE` (written in UTC, with a `TZID`, or date-only) and
  `RDATE`-only series
- overrides with inherited or their own durations, and cancellations
- both DST transitions (the repeated hour and the spring-forward gap), date-only `UNTIL`, and
  UTC and floating times
- a feed before and after edits
- a fake Telegram Bot API server (commands, inline-button callbacks, concurrent chats, blocked
  users)
- the Discord adapter against fakes of interactions, messages and channels (slash commands and
  their localisation, embeds, buttons, DMs and mentions, closed DMs, deleted channels) and a
  Polish/English table test of the free-text matcher
- delivery: a failed reminder is retried with back-off and stops after three tries, one platform
  failing does not repeat the other, a message cut short or timed out is not resent, a failed
  database write does not resend, overlapping passes do not wait for each other or send twice,
  and the reminder pass runs the same number of queries for one chat as for twenty
- races: per-chat ordering under random delays, one busy chat versus the shared slots, and
  background jobs meeting `/forget` or a feed switch half-way
- hostile feeds (sub-daily and impossible rules, too many lessons) and SSRF address forms
- the English/Polish catalogue (every key in both languages), onboarding, rate limiting, the
  health endpoint and heartbeat, JSON logging and token redaction, and the rolling demo timetable
- the README demo chat, which has to match what `scripts/demo_transcript.py` prints
