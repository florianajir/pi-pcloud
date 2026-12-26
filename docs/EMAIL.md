# Email & Notifications

Push notifications are the primary channel in this stack — see [ntfy topics](MONITORING.md#ntfy-topics). Email is for what must reach a person who is not looking at their phone: password resets, identity verification, sharing notifications and emergency vault access.

One set of SMTP credentials in `.env` serves every service that can read them ([Configuration → Email](CONFIGURATION.md#email)); apply changes with `make restart`. Most large mail providers refuse the account password over SMTP: generate an **app password**.

- **Sender.** Every service sends from `EMAIL`, except Nextcloud: `${MAIL_FROM_ADDRESS}@${HOST_NAME}` (local part `nextcloud` by default).
- **Port 587 with STARTTLS is the default.** Moving to implicit TLS on 465 means editing the files of four services — Authelia (`submission://` in `config/authelia/configuration.yml.template`), Forgejo (`FORGEJO__mailer__PROTOCOL=smtp+starttls`), Vaultwarden (`SMTP_SECURITY=starttls`, `force_tls` for 465) and Yuvomi (add `EMAIL_SMTP_SECURE=ssl`) — and setting `SMTP_ENCRYPTION` (LLDAP), `SMTP_SECURE` (Nextcloud) and `SMTP_SSL` (n8n) in `.env`. Beszel switches by itself. ntfy and Shelfmark get only the host and port, with no TLS mode set here: check their own documentation before relying on their mail over 465.
- **To run without email**, leave `SMTP_HOST` empty or `localhost`. The stack starts normally (Authelia has `disable_startup_check` on) and delivery fails silently. Enrolling a second factor then takes [a command](INSTALLATION.md#1-create-your-users-in-lldap).

## Who sends what

Configured from `.env`:

| Service | Sends |
|---------|-------|
| **Authelia** | 2FA enrolment, password reset, identity verification |
| **Nextcloud** | Share notifications, activity digests, password resets |
| **LLDAP** | Self-service password reset links |
| **Vaultwarden** | Invitations, and the whole emergency-access flow (invite, grant, takeover notice), which is useless without working SMTP — see [Security](SECURITY.md#vaultwarden) |
| **n8n** | Invitations, password resets and sharing notifications (`N8N_SMTP_*`); a workflow's Send Email node uses its own SMTP credential |
| **Forgejo** | Notification mail (`FORGEJO__mailer__*`) |
| **Shelfmark** | Email delivery to a recipient each user sets in Shelfmark; `scripts/shelfmark-pre-start.sh` only renders the transport |
| **ntfy** | A message forwarded by email, when its publisher asks for it |
| **Yuvomi** | Notifications, for whoever turns that channel on, and the shopping lists and invitations people send |
| **Beszel** | Alert emails, configured through its API by `scripts/beszel-agent-bootstrap.py` |

Configured in their own UI, if you want them:

| Service | Where | Notes |
|---------|-------|-------|
| **Immich** | Admin → Settings → Notification settings | Reuse the same `SMTP_*` values |
| **Uptime Kuma** | Settings → Notifications → SMTP | A second channel beside the bootstrapped ntfy notifications |
| **Kavita** | Settings → Email | Usually unnecessary with SSO — see [Installation](INSTALLATION.md#4-kavita--one-manual-step) |

## Testing it

- **Authelia** — `https://auth.<HOST_NAME>` → Settings → add or verify an email, or reset a password.
- **Nextcloud** — Administration → Basic settings → Send test email.
- **Beszel / Uptime Kuma** — send a test notification from their settings.

Delivery failing? See [Troubleshooting → Email](TROUBLESHOOTING.md#email).
