# Running plan-bot

How to configure, deploy and watch your own copy. The README has the short version.

## Configuration

All settings are environment variables; [`.env.example`](../.env.example) lists every one with
a comment, and [`deploy/termux/env.example`](../deploy/termux/env.example) is the same for a
Termux install. The ones you are most likely to touch:

| Variable | Default | What it does |
|---|---|---|
| `DISCORD_BOT_TOKEN`, `TELEGRAM_BOT_TOKEN` | empty | At least one; each enables its platform |
| `DISCORD_DEV_GUILD_ID` | empty | Sync slash commands to one test server instantly (`DISCORD_GUILD_ID` is the old name and still works) |
| `DATABASE_URL` | SQLite in `./data/` (checkout) or `/data/` (Docker) | Set for PostgreSQL or an absolute SQLite path |
| `PLAN_BOT_TIMEZONE` | `Europe/Warsaw` | The one timezone every time is shown in |
| `PLAN_BOT_REFRESH_MINUTES` | 30 | How often each feed link is downloaded again |
| `PLAN_BOT_TICK_SECONDS` | 30 | Scheduler resolution: reminders are at most this late |
| `PLAN_BOT_HEALTH_PORT` | 0 (off) | HTTP `GET <PLAN_BOT_BASE_PATH>/healthz` on `PLAN_BOT_HEALTH_HOST` |
| `PLAN_BOT_HEARTBEAT_FILE` | empty (Docker: `/tmp/plan-bot.heartbeat`) | Touched every tick interval while ticks succeed; `plan-bot healthcheck` reads it |
| `PLAN_BOT_LOG_FORMAT` | `text` | `json` writes one object per line |

## Docker

```bash
cp .env.example .env          # paste the token(s)
docker compose up -d --build
docker compose ps             # shows "healthy" once the scheduler has ticked
docker compose logs -f bot
```

The SQLite database lives in the `plan-bot-data` volume as `/data/plan-bot.db`. Leave
`DATABASE_URL` out of `.env` for that: a relative SQLite URL there would resolve against the
container's working directory and land in `/data/data/`. (An `.env` copied from an older
`.env.example` has exactly that line; the data is still inside the volume, just one directory
deeper. Remove the line and move the file up if you want it tidy.)

For PostgreSQL run `docker compose --profile postgres up -d --build` and set
`DATABASE_URL=postgresql+asyncpg://planbot:planbot@postgres:5432/planbot` in `.env`. Outside
Docker, install the extra with `uv sync --extra postgres`. Migrations run on start;
`plan-bot migrate` applies them without starting the bot.

## Health

- **Container health check.** The image runs `plan-bot healthcheck` every minute. While the last
  finished tick had every job succeed (each one reads the database), the scheduler touches
  `PLAN_BOT_HEARTBEAT_FILE` once per tick interval, also in the middle of a tick that is busy
  sending for minutes. The check fails once the file is older than four ticks, at least two
  minutes. A blocked event loop or a tick that failed (database down) turns the container
  unhealthy. Docker only reports it; restarting on it is up to your orchestrator.
- **HTTP endpoint.** With `PLAN_BOT_HEALTH_PORT` set, `GET <base path>/healthz` returns 200 with
  `{"status": "ok", ...}` while the database answers and the scheduler ticks, and 503 otherwise.
  It listens on `127.0.0.1` and exposes no user data.

## What happens when things fail

- **Rate limiting.** Every chat has a token bucket (default: a burst of 10 commands, then 30 per
  minute). Commands that download a feed or read an upload cost 4 tokens and also draw from a
  second bucket that holds one token and refills every 45 s (`PLAN_BOT_HEAVY_INTERVAL`), so one
  chat can start about one heavy command per 45 s instead of seven per minute. A throttled chat is
  warned once, then ignored until it has tokens again.
- **Feed errors.** A failing feed is retried with exponential back-off, the stored snapshot keeps
  answering `/next` and reminders, and the chat is told once after the third failure. Identical
  links share one download for two minutes (at most 32 MB cached), at most four downloads run
  at once, at most one per host, and one download may take at most 10 s. Links must use port 80,
  443, 8080 or 8443 (any port with `PLAN_BOT_ALLOW_PRIVATE_URLS`). Error messages and logs never
  contain parser output or host names. Feeds are refreshed in the background, so slow servers do
  not delay reminders.
- **A message that cannot be sent.** A reminder, weekly summary or re-upload notice is recorded
  as sent only after Discord or Telegram accepted it. If the send fails, it is tried again on a
  later tick, 30 s and then 60 s later, three tries in all; after that it is dropped with a
  warning in the log. When the message may already be in the chat (a long message failed after
  its first part, or the platform did not answer in time) it counts as sent: a rare lost
  reminder is better than the same one three times. A user with closed DMs is not retried at
  all, and a chat whose platform is not running (its token unset) gets failures, not silent
  drops. Change alerts are not retried: a failed one is lost.
- **Restarts.** Chats, settings, snapshots and the sent markers are in the database, so a restart
  does not repeat a reminder that was delivered. The exception is a crash, or a failed database
  write followed by a restart, between delivering a reminder and recording it; that one
  reminder can arrive twice. Reminders are
  matched against UTC instants, and series that carry a timezone are expanded in that timezone,
  so they stay right across DST switches.
- **Blocked bot.** When Telegram reports that a user blocked the bot, that chat's data is deleted.
  On Discord a user who closed their DMs keeps the timetable but loses pushes; a deleted channel
  or account has its data deleted (see [discord.md](discord.md)).
- **Logs.** Chat ids are logged as a short keyed hash (HMAC with a key derived from the bot token,
  so it cannot be reversed by hashing every possible id) and anything that looks like a bot token
  is redacted.

Run one instance per database: the scheduler and Telegram long polling assume a single process.

## Self-hosting on Termux


[`deploy/termux/`](../deploy/termux) runs the bot as a plain process on a self-hosted server running
Termux (no Docker).
Everything is configured through environment variables; the bot only makes outgoing connections
(the Discord gateway, Telegram long polling), so no port has to be opened.

```bash
pkg install git
git clone https://github.com/MaciejZiel/plan-bot.git && cd plan-bot
bash deploy/termux/install.sh         # installs with Discord support (WITH_DISCORD=0 to skip)
nano ~/.config/plan-bot/env           # paste DISCORD_BOT_TOKEN (and/or TELEGRAM_BOT_TOKEN)
~/plan-bot/start.sh                   # runs in the foreground; Ctrl+C stops it
```

- `install.sh` creates a virtualenv in `~/plan-bot`, builds the dependencies (pure-Python
  fallbacks for aiohttp's C helpers, `greenlet` is compiled with clang), copies `env.example` to
  `~/.config/plan-bot/env` (mode 600) and installs the Termux:Boot hook.
- `start.sh` loads that file, applies migrations, refuses to start a second instance and shuts
  down cleanly on `SIGTERM`.
- With the **Termux:Boot** app installed, `~/.termux/boot/plan-bot` starts the bot after a reboot
  (holding a wake lock) and restarts it 15 seconds after any exit. Logs go to
  `~/plan-bot/logs/plan-bot.log` (rotated at 5 MB).
- `nginx-plan-bot.conf` is a location snippet exposing only `/plan-bot/healthz` through the
  reverse proxy. Pair it with a Cloudflare Tunnel or Tailscale Funnel if you want a public health
  URL; the bot works without it.
- SQLite is the default (`~/plan-bot/data/plan-bot.db`). For PostgreSQL create a dedicated
  database and role and set `DATABASE_URL=postgresql+asyncpg://...`; `asyncpg` has to be compiled
  under Termux, so SQLite is the easier choice for one small bot.
- Python 3.12 to 3.14 is supported (CI runs 3.12 and 3.14); Termux ships 3.14.

> The scripts were checked with `bash -n` and the full start path (migrate, run, health check,
> graceful stop) was exercised on Linux against a local fake Telegram API, but they have not yet
> been run on a real Termux device.


## Privacy


The public Discord bot has a short [privacy policy](../PRIVACY.md) and [terms](../TERMS.md).

- An ICS link is often a **personal secret**: anyone who has it can read your timetable, and
  some links reveal your name or student ID. plan-bot stores the link in its database so it can
  refresh it. Only run the bot on infrastructure you trust, and keep the database private.
- plan-bot never shows the path or query of a link in chat (`/status` shows only
  `https://host/…`). Logs never contain bot tokens.
- Stored data per chat: chat ID, language, feed link, settings, the lesson snapshot and which reminders
  were sent. `/forget` deletes all of it immediately (cascading delete).
- On Telegram, in a group chat everybody in the group shares the same feed and settings. On
  Discord every user has their own, answers to slash commands are only visible to the asker, and
  answers to a mention in a server are sent by DM.
- Message contents are never stored. Only commands and, on Discord, DMs and mentions addressed to
  the bot are processed, and the text is used only to pick a command. The bot needs no
  message-content intent.
- A feed link posted as a normal message in a server is visible to the channel: use `/subscribe`
  (private answer) or a DM with the bot.
