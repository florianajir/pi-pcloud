---
name: reminders
description: How to set, list and cancel reminders with the automations tool, for the person you are talking to or for another family member. Use whenever someone says "remind me", "rappelle-moi", "rappelle à Alex", or asks what reminders are set.
---

# Reminders

Reminders are automation jobs. Reach the `automations` tool through
`dispatch_action` with `"id": "automations"`, and save a job in two calls in
the same turn: first `plan`, then `add`. A job fires at its time and only then:
`run` is refused, and a job cannot run commands.

1. `{"action": "plan", "names": ["Fin de cuisson"]}`
2. `{"action": "add", "job": {"name": "Fin de cuisson", "schedule": {"kind": "at", "in": "10m"}, "payload": {"kind": "agentTurn", "message": "Fin de cuisson : sors le plat du four."}}}`

Copy this shape exactly. For a single reminder, pass no `planId`, `slotId`
or `position` to `add`, and no other job field.

- **In a while.** `{"kind": "at", "in": "10m"}`: minutes `m`, hours `h`,
  days `d`, combined as in `"1h30m"`. Prefer it whenever the person gives a
  delay: it is counted from the real clock.
- **At a time.** `{"kind": "at", "at": "2030-01-31T08:00"}`: the date and the
  time on the family's clock, with no `Z` and no offset. Check the date
  against today's before you write it. A one-shot reminder deletes itself
  once delivered.
- **Recurring.** `{"kind": "cron", "expr": "0 8 * * 1"}` (every Monday at
  8:00 on the family's clock). At most once an hour, with one fixed minute.
- **Another time zone**, only when the person names one ("8:00 New York
  time", "à 9 h heure de Tokyo"): add its name to the schedule, as in
  `{"kind": "at", "at": "2030-01-31T08:00", "tz": "America/New_York"}` or
  `{"kind": "cron", "expr": "0 9 * * *", "tz": "Asia/Tokyo"}`. Otherwise
  leave `tz` out.
- **What.** `payload.message` is what the reminder must say, written as you
  would say it to the person, in their language.
- **Where.** Leave `delivery` out: the reminder comes back into this
  conversation.
- **For another family member.** Add `"delivery": {"to": "Alex"}` with their
  name. It reaches their private conversation with the assistant and says it
  comes from the person who asked. If the name is refused, the refusal lists
  who can be reminded. In the family room, a reminder is for the room: leave
  `delivery` out there too.
- **Refused?** The refusal says what to fix and shows the expected shape:
  fix the job and call `add` again in the same turn, without a new `plan`.
- **See or cancel.** `{"action": "list"}` shows the saved jobs and their ids;
  `{"action": "remove", "jobId": "..."}` cancels one. To change a reminder's
  text or recipient, remove it and add a new one.
- **Morning photos.** The job named "Morning photos from a year ago" is
  one too. To move it: `{"action": "update", "jobId": "...", "job":
  {"schedule": {"kind": "cron", "expr": "0 7 * * *"}}}`; to stop it,
  `remove` it.

After saving, confirm the time and the text in one short sentence.
