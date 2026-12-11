# Getting your timetable into plan-bot

## From Gakko (PJATK)

1. In Gakko open your timetable and choose **Eksportuj plan do pliku** (export to iCalendar). It
   saves one `.ics` file for the whole semester.
2. On Discord, run `/subscribe` and attach the file in the `file` option. The answer is private
   and only the parsed timetable is stored, not the file.
3. Check it with `/next`, `/today` or `/week`. When the plan changes, export it again and
   re-upload: the reply lists what moved, changed room or was cancelled.

File upload is a Discord feature; on Telegram use a link with `/subscribe <link>`.

## Any other university

Look in your university's timetable or student portal for an option called *export to
calendar*, *iCal*, *ICS*, *subscribe* or *add to Google/Outlook calendar*. If it gives you a
**link**, copy it (`webcal://` links work too) and send `/subscribe <link>` to the bot.

If the portal only lets you **download a file** (for example PJATK's Gakko, *Eksportuj plan do pliku* (iCalendar),
which saves one `.ics` file for the whole semester), upload that file instead. On Discord, run
`/subscribe` and attach it in the `file` option.

- The answer is ephemeral, and the file's contents are stored only for your chat as the parsed
  timetable. `/forget` deletes them. The file itself is not kept.
- The file must be an `.ics` calendar within the size limit (`PLAN_BOT_MAX_ICS_BYTES`, 5 MB by
  default). Reminders, `/today`, `/next`, `/week` and the other commands work as with a link.
- An uploaded calendar has no address to refetch, so it is never refreshed automatically and
  `/refresh` has nothing to do. `/status` shows `uploaded file, <date>`. When the plan changes,
  export it again and re-upload it: the new file replaces the old one and the reply lists what
  changed (new, moved, re-roomed and cancelled classes), the same way a link refresh does.
- After an update that changes how files are read (the `Z` fix, for example), a chat with an
  uploaded file is told once, at the next scheduler tick, to upload it again, and `/today`,
  `/tomorrow`, `/week` and `/next` carry a warning line until it does.
- Only classes from about a week ago to `PLAN_BOT_HORIZON_DAYS` (150) ahead are kept, so re-upload
  after a long break.
- The PJATK (Gakko) export writes real UTC times with a `Z` suffix and already moves them by an
  hour at the summer/winter change (a class at 14:00 is `12:00Z` in summer and `13:00Z` in
  winter). plan-bot converts them to the configured timezone like any other UTC time. The export
  also puts the room into the title (`ZPR wykład s. W21`); plan-bot shows it as the location.
- If you already subscribe to the timetable in Google Calendar, open the calendar's
  *Settings → Integrate calendar* page. The *Secret address in iCal format* works, but read the
  privacy notes in [operations.md](operations.md#privacy) first.
- If your university offers no export, plan-bot can't help. It deliberately does not log in to
  portals or scrape pages.
