# Discord details

The public bot runs on Discord. This page covers what the Discord adapter does differently
from Telegram, why timetables belong to users and not channels, and the invite link.

## What you get

- **Slash commands** with Polish and English descriptions (`pl`, `en-US`, `en-GB`; other
  locales see English): `/help`, `/demo`, `/subscribe`, `/next`, `/today`, `/tomorrow`, `/week`,
  `/remind set|start|list|off`, `/lang`, `/forget`, plus `/groups`, `/filter`, `/changes`, `/summary`,
  `/refresh` and `/status`. They work in servers and in DMs.
- **Embeds** with the subject, time range, room, teacher and a live countdown ("starts in 25
  minutes", Discord renders it in the reader's language), a green card for a class in progress,
  strike-through for cancelled classes.
- **Buttons** under every answer (Next class, Today, Tomorrow, Week, Next week; reminder presets
  after `/demo` and `/subscribe`) that mirror the Telegram keyboard. They carry no state, so they
  keep working after a restart.
- **Plain questions** in a DM, or after mentioning the bot in a server: "kiedy mam następne
  zajęcia?", "co mam jutro", "plan na tydzień", "what's next", "remind me 30 min before",
  "po polsku". Matching is a keyword table (Polish and English, diacritics ignored, one typo
  tolerated), not a model. Text it does not understand gets a short list of what the bot can do.
  Deleting your data by free text asks for a button confirmation first.
- **Language** follows `interaction.locale` on first contact (Polish clients get Polish);
  `/lang en|pl` overrides it.

## Whose timetable? (a design decision)

A timetable belongs to the **user**, not to the channel: every Discord user has their own feed,
filter and reminders, and the answer to a slash command is **ephemeral** (only the person who
asked sees it) everywhere except the user's own DM with the bot, including group DMs and other
people's DMs where a user-installed command runs. A shared channel timetable (one feed for the whole group) is not
supported on purpose: it would need permission rules (who may change it?), and the common use
case, "my plan", works per user.

Rows created by an earlier version were keyed by channel id. A row keyed by a user's DM channel
is moved to that user the first time they talk to the bot in that DM (if the user already set
things up again, the old row is dropped so nothing arrives twice). A row keyed by a server
channel is shared, so it stays: it is still delivered to that channel and is removed
automatically once the bot can no longer post there (channel deleted, bot removed or its
permission revoked).

Consequences:

- Reminders, change alerts and the weekly summary arrive as **direct messages**. If a user closed
  their DMs (or the bot can no longer reach them), the bot **switches that user's pushes off**
  (reminders, change alerts, summary) and keeps the timetable, so slash commands keep working.
  `/remind set` turns reminders on again after the user allows DMs.
- If the target no longer exists (a deleted legacy channel, a deleted account, an uninvited bot),
  its data is deleted instead of being retried forever.
- A **mention in a server** cannot get an ephemeral answer (Discord only has those for
  interactions), so the channel sees a short note and the answer, which is personal, goes to the
  author **by DM**. If their DMs are closed, the note points to the slash commands instead.
  Help and the "I did not get that" hint are not personal and are answered in the channel.
- `/subscribe` without a link opens a form; with a link the answer is ephemeral, and so is the
  "used /subscribe" line that shows the option, so nobody else sees the link either way. A link
  **posted as a message** after a mention is public, so the bot suggests deleting it.

## Intents

Only non-privileged intents are requested: `guilds`, `guild_messages` and `dm_messages`. Slash
commands, buttons and forms need no intent at all. The privileged **Message Content** intent is
**not** required: per the [discord.py documentation][intents] (and Discord's), message content is
delivered without it for messages sent in DMs to the bot and for messages that mention the bot,
which are exactly the two cases the bot reads. Ordinary server chatter has an empty body, and the
bot ignores it. Leave all three privileged intents (Presence, Server Members, Message Content)
switched off in the Developer Portal.

[intents]: https://discordpy.readthedocs.io/en/stable/api.html#discord.Intents.message_content

## Invite URL and permissions

The public demo's application ID is `1559599102084521994`. To run your own copy, replace it with
the *Application ID* from your Developer Portal (General Information):

```text
Server install (slash commands + mentions):
https://discord.com/oauth2/authorize?client_id=1559599102084521994&scope=bot+applications.commands&permissions=84992

User install (DMs and every server, no invite per server; needs "User Install" enabled):
https://discord.com/oauth2/authorize?client_id=1559599102084521994&integration_type=1&scope=applications.commands
```

`permissions=84992` is the sum of the four bits the bot needs for mentions: **View Channels**
(1024), **Send Messages** (2048), **Embed Links** (16384) and **Read Message History** (65536;
needed to reply to a message). Slash commands, buttons and DM reminders need no channel
permission at all, so a server admin can also invite the bot with `permissions=0` and use only
slash commands. The bot never asks for Administrator, Manage \* or Read Message Content.

