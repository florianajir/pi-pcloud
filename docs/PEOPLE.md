# People

Adding someone, closing one of their services, removing them. Their password and groups live in LLDAP (`https://lldap.<HOST_NAME>`), but each service creates an account of its own at their first sign-in, and keeps it, with its open sessions, when LLDAP's goes: leaving takes more than one step.

The commands run on the Pi, in the project directory. `make people` applies LLDAP's groups at once to the VPN, to Nextcloud's [families](SECURITY.md#keeping-families-apart) and to the assistant. It also sets up what waited for someone's first sign-in to a service: the assistant's keys to their Nextcloud, Immich and Paperless accounts, Lidarr in digarr and Trackhop, the server in Beszel, an administrator's role and their photo in [Yuvomi](ARCHITECTURE.md#the-household-organiser), which also finds the address books shared since. `pi-pcloud-people.timer` runs it every morning at 07:30, and so does every start. It is safe while people use the services: only the assistant restarts, when the household or the administrators changed, and Grafana, when one of its keys did. It says what it changed, names a step that failed and can be run again. The sign-in page and the hub follow by themselves, within five minutes.

## Adding someone

1. **Create their account** in LLDAP, under **Admin → Users**, with an email address that is theirs alone: Nextcloud names their account after it. The username is for life ([why](#never-give-a-username-to-someone-else)): at least two characters, starting with a letter, or Headscale refuses it, and not `stack`, the VPN's own account.
2. **Add them to their groups**: `household` for someone who lives there. For anyone else, one `family-<name>` group, which you create for the first of them, and an `app-` group for each service: `app-immich`, `app-nextcloud`, `app-chat`. They open that service and [the VPN to reach it](TAILSCALE.md#who-reaches-what). `app-kavita` and `app-audiobooks` open theirs [in the browser, without the VPN](SECURITY.md#kavita-and-audiobookshelf-open-without-the-vpn). In Nextcloud people [find and share with their own family alone](SECURITY.md#keeping-families-apart).
3. **Run `make people`**, once for several people. Until then, or the next morning, their phone joins the VPN but reaches nothing.
4. **Send them** `https://hub.<HOST_NAME>`, their username, and one instruction: choose a password with "Reset password" on the sign-in page. That needs [SMTP](EMAIL.md). Without it, set a first password in LLDAP and give it to them in person, and generate the second factor the VPN asks for with [a command](INSTALLATION.md#1-create-your-users-in-lldap). The hub links to a page they should read first: who can see what, the VPN, backups, leaving.
5. **Check with them**, on their phone and away from your Wi-Fi: the hub says "You are connected", and a photo they take arrives in Immich. Someone in `app-kavita` or `app-audiobooks` alone sees neither: check that the service opens from the hub.

## Closing one service

1. Remove them from its `app-` group. New sign-ins are refused, but the ones already open go on.
2. Run `make people`. Without any `app-` group left, their devices reach nothing.
3. Do the row of that service below: 3 for Nextcloud, 4 for Immich, 5 for the chat. Kavita and Audiobookshelf close from the internet within five minutes; if another group still gives them the VPN, also delete their account in the service. In Kavita, delete it in any case: a Kobo [syncs with a key of its own](SECURITY.md#kobo-sync-skips-the-portal), which works until then.

## Removing someone

**Their data first.** Ask them to download their files and photos, and to delete the links they shared from Immich, before step 1: afterwards they can no longer sign in. Until step 8, you can still give their Nextcloud files to someone else, even once their account is disabled:

```bash
docker exec pi-nextcloud php occ files:transfer-ownership <THEIR_EMAIL> <OTHER_EMAIL>
```

The public links to those files open again, under their new owner, who has to delete them.

**Then close, and only then delete.** Steps 1 to 7 end every access but a Kobo's, which ends with step 8; the data goes with step 8 too, and with step 4 for the photos.

| Step | How | What it closes | Check |
|------|-----|----------------|-------|
| 1. Sign-in | In LLDAP, remove them from every group | New sign-ins, within five minutes. Nothing already open | The hub shows them no service |
| 2. VPN, assistant | `make people` | Their devices reach nothing. For the household, the assistant and its keys to their accounts | It ends with "LLDAP's groups are applied", with no warning that the VPN still opens to them |
| 3. Nextcloud | `docker exec pi-nextcloud php occ user:disable <THEIR_EMAIL>` | Sessions, app passwords, synced calendars, public links and published calendars, at once | A link they shared answers 404 |
| 4. Immich | **Administration → Users**, delete the account. If they left shared links, tick **Queue user and assets for immediate deletion** | Sessions, API keys and shared albums, at once | A link they shared no longer opens |
| 5. Chat | In the room `#admins:chat.<HOST_NAME>`: `!admin users deactivate @<USERNAME>:chat.<HOST_NAME>` | Sessions, and every room, which they leave. Their messages stay | The command answers that the user has been deactivated |
| 6. Devices | `docker compose exec headscale headscale nodes list`, then for each of theirs `docker compose exec headscale headscale nodes delete --identifier <ID>` | Their registration on the VPN: the device is signed out | The list no longer shows them |
| 7. Second factor | `docker exec pi-authelia authelia storage user totp delete <USERNAME>`, then `docker exec pi-authelia authelia storage user webauthn delete <USERNAME> --all` | Their authenticator app and security keys, which would serve the next account of that name | The first command fails when they had no authenticator app |
| 8. Accounts | `docker exec pi-nextcloud php occ user:delete <THEIR_EMAIL>`, delete their account in Kavita and Audiobookshelf if they had one, then the one in LLDAP | Their Nextcloud data, their reading progress, their Kobo's sync, within fifteen minutes, and the session still open on the sign-in page, within five | LLDAP no longer lists them |

- **When only LLDAP's `admin` is left in `household`**, step 2 takes the group for one emptied by mistake: the VPN stays open to its last members, and a warning names them. If they did leave, delete `config/headscale/policy.hujson`, then run `make people` again.
- **Immich keeps the account seven days before it removes it**, and until then the links it shared stay open. No administrator can list or delete them, hence the immediate deletion, which cannot be undone.
- **What can be undone.** Until step 8, put the groups back and run `make people`, then `occ user:enable` for Nextcloud and **Restore** for Immich, within the seven days: the sessions, app passwords, API keys and links they had work again. Tuwunel has no command to undo a deactivation.
- **Someone who leaves the household** has an account in every service they used, not only in these three: go through [the list](SECURITY.md#per-service-protection), and [Vaultwarden's sessions](SECURITY.md#vaultwarden). Yuvomi ends a session only after 90 days without a visit: remove them in its **Settings → Household → Members**, which closes theirs at once and keeps what they added to the shared lists. Two things are left to do for [the assistant](AI.md#when-someone-leaves-the-household). If they knew `PASSWORD`, [rotate it](CONFIGURATION.md#changing-passwords).
- **Backups keep what was deleted** for about four months, the time the [last monthly snapshot](BACKUP.md#what-is-backed-up) takes to go.

## Never give a username to someone else

The services recognise people by it, not by their address or their password. Someone given the username of a person who left gets:

| Service | What they get |
|---------|---------------|
| Immich | The first person's account and photos, if it was not deleted |
| Chat | The same account and its rooms. Refused if it was deactivated |
| VPN | The same Headscale account: the devices the first person left there get the second one's access |
| Sign-in page | The first person's second factor, unless step 7 deleted it. A session the first one left open there signs in as the second |
| Kavita, Audiobookshelf | The first person's account and reading progress, if it was not deleted |
| Yuvomi | The first person's account, unless an administrator removed it |
| Assistant | The first person's [conversations, notes and reminders](AI.md#when-someone-leaves-the-household) |

Nextcloud goes by the email address instead: the same address gets the same account.
