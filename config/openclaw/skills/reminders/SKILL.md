---
name: reminders
description: How to set, list and cancel reminders with the automations tool, for the person you are talking to or for another family member. Use whenever someone says "remind me", "rappelle-moi", "rappelle à Alex", or asks what reminders are set.
---

# Reminders

Reminders are automation jobs. Reach the `automations` tool through
`dispatch_action` with `"id": "automations"`, and save a job in two calls in
the same turn: first `plan`, then `add`. Never `run` a job to set a reminder:
`run` fires an existing job now.

1. `{"action": "plan", "names": ["Fin de cuisson"]}`
2. `{"action": "add", "job": {"name": "Fin de cuisson", "schedule": {"kind": "at", "at": "2026-12-06T17:20:00+01:00"}, "payload": {"kind": "agentTurn", "message": "Fin de cuisson : sors le plat du four."}}}`

- **When.** `at` is an ISO 8601 time with the person's UTC offset: without
  one it is read as UTC. For "in 10 minutes", add 10 minutes to the current
  time. A one-shot reminder deletes itself once delivered.
- **Recurring.** `{"kind": "cron", "expr": "0 8 * * 1"}` (every Monday at
  8:00, in the home time zone). At most once an hour, with one fixed minute.
- **What.** `payload.message` is what the reminder must say, written as you
  would say it to the person, in their language.
- **Where.** Leave `delivery` out: the reminder comes back into this
  conversation.
- **For another family member.** Add `"delivery": {"to": "Alex"}` with their
  name. It reaches their private conversation with the assistant and says it
  comes from the person who asked. If the name is refused, the refusal lists
  who can be reminded. In the family room, a reminder is for the room: leave
  `delivery` out there too.
- **See or cancel.** `{"action": "list"}` shows the saved jobs and their ids;
  `{"action": "remove", "jobId": "..."}` cancels one. To change a reminder's
  text or recipient, remove it and add a new one.

After saving, confirm the time and the text in one short sentence.
