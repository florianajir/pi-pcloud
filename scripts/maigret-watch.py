#!/usr/bin/env python3
"""The weekly check of each household member's email address, sent to them in
a direct message from @assistant.

Everyone the assistant answers is checked: openclaw-bootstrap.py's cache of
LLDAP's household. Only those with an email in LLDAP and a Matrix account: the
report is only ever delivered there.

Each run, for each person:
1. Breaches: XposedOrNot's free API lists the known data breaches that
   exposed the address, with what each exposed. The address itself goes to
   XposedOrNot; it offers no hash-prefix search for emails.
2. Accounts: maigret searches the address's local part, the most likely
   username, on the 500 most visited sites, inside pi-maigret with `docker
   exec`, so the requests leave from the same container as a search on its
   page. A made-up name is searched first: a site that claims an account under
   it claims one under any name, some only now and then, so its hits are
   dropped until it has claimed none for STALE_DAYS.
3. What is known is kept per person (DATA_LOCATION/maigret/watch): each breach
   and each account with when it was first seen. An item is news once, the
   first time it is seen. An account missing from a run is not reported lost:
   a site that failed this time looks the same. Accounts unseen for STALE_DAYS
   are forgotten, and so is the record of someone who left the household.
4. What a person has not been told yet is sent to them as a notice from
   @assistant, in a direct conversation of its own: a script cannot write into
   the encrypted one they talk to the assistant in.

Run by maigret-watch.timer (config/systemd/system), and only with the
assistant, whose account sends the messages. --dry-run prints the messages
instead and writes nothing; it still queries XposedOrNot and maigret.
"""

import argparse
import fcntl
import html
import json
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from openclaw_lib import (
    ASSISTANT_BOT_LOCALPART,
    MATRIX_PASSWORD,
    OPENCLAW_ENV_FILE,
    assistant_people,
    matrix_account_exists,
    matrix_api,
    matrix_login,
    matrix_logout,
)
from pilib import (
    container_is_running,
    die,
    docker,
    fix_ownership,
    get_env_value,
    log,
    log_error,
    log_warn,
    read_env_value_from_file,
    read_json,
    resolve_data_location_path,
    safe_chmod,
    service_enabled,
    write_file_atomic,
)

CONTAINER = "pi-maigret"
# What goes on maigret's command line and into its report's file name: nothing
# that could read as an option or a path.
USERNAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])?$")
STALE_DAYS = 60
# A search of 500 sites takes about a minute per username.
SCAN_TIMEOUT = 1800
XON_CHECK = "https://api.xposedornot.com/v1/check-email/{email}?details=true"
# XposedOrNot allows 2 requests a second from one address.
XON_SPACING_S = 1.0
XON_TIMEOUT_S = 30
FALSE_POSITIVES = "false-positives.json"
ROOMS = "rooms.json"
ROOM_NAME = "Weekly check"
ROOM_TOPIC = "The data breaches that exposed your email address, and the accounts found under its username."
ACCOUNTS_CAVEAT = "A username is often used by other people too: check that each account is really yours."
BREACHES_ADVICE = "If a breach exposed a password you still use, change it there and wherever you reused it."
# XposedOrNot's terms ask for it wherever its data is shown.
ATTRIBUTION = "Breach data: XposedOrNot (https://xposedornot.com)."
# A first report can run to a hundred items; the rest stays on record.
MAX_POSTED = 40


@dataclass
class Person:
    uid: str
    agent: str
    name: str
    email: str

    @property
    def username(self) -> str:
        """The address's local part without a +tag, or "" when maigret cannot
        take it."""
        local = self.email.split("@", 1)[0].split("+", 1)[0].lower()
        return local if USERNAME.fullmatch(local) else ""


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def household(people: list[dict]) -> list[Person]:
    """The assistant's people who have an email address to check."""
    checked = [
        Person(uid=p["id"], agent=p["agent"], name=p.get("name") or p["id"], email=p["email"].strip().lower())
        for p in people
        if p.get("email", "").strip()
    ]
    if len(checked) < len(people):
        log(f"{len(people) - len(checked)} person(s) have no email address in LLDAP and are not checked")
    return checked


# --- Breaches ---


def parse_breaches(payload: dict) -> dict[str, dict] | None:
    """{breach name: breach} from a check-email answer, or None when the
    answer is an error rather than a result. "Not found" is a clean result:
    no breach is known, or the person asked XposedOrNot to hide them."""
    if payload.get("Error") == "Not found":
        return {}
    details = payload.get("breach_details")
    if payload.get("status") != "success" or not isinstance(details, list):
        return None
    breaches = {}
    for detail in details:
        name = str(detail.get("name") or "").strip()
        if name:
            breaches[name] = {
                "name": name,
                "date": str(detail.get("breach_date") or "")[:10],
                "exposed": [str(item) for item in detail.get("exposed_data") or []][:8],
            }
    return breaches


def breaches_of(email: str) -> dict[str, dict] | None:
    url = XON_CHECK.format(email=quote(email, safe="@"))
    request = urllib.request.Request(url, headers={"User-Agent": "pi-pcloud", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=XON_TIMEOUT_S) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            payload = json.loads(error.read())
        except (json.JSONDecodeError, OSError):
            return None
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None
    return parse_breaches(payload) if isinstance(payload, dict) else None


# --- Accounts ---


def claimed_accounts(ndjson: str) -> dict[str, dict]:
    """{profile URL: account} from a maigret ndjson report: claimed accounts
    only, without the data maigret extracted from the page."""
    accounts = {}
    for line in ndjson.splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        status = entry.get("status") or {}
        if entry.get("is_similar") or status.get("status") != "Claimed":
            continue
        url, site = entry.get("url_user") or "", entry.get("sitename") or ""
        if not site or not url.startswith(("https://", "http://")):
            continue
        accounts[url] = {"site": site, "url": url, "username": entry.get("username") or ""}
    return accounts


def scan(username: str, label: str) -> dict[str, dict] | None:
    """The accounts claimed under this username, or None when maigret could
    not produce a report. Without following the usernames a profile names:
    those are often someone else's."""
    out = f"/tmp/maigret-watch/{label}"
    try:
        docker(
            "exec", CONTAINER, "maigret", username, "-J", "ndjson", "-fo", out,
            "--no-color", "--no-progressbar", "--no-recursion", timeout=SCAN_TIMEOUT,
        )  # fmt: skip
        report = docker("exec", CONTAINER, "cat", f"{out}/report_{username}_ndjson.json", timeout=120)
        return claimed_accounts(report.stdout) if report.returncode == 0 else None
    except subprocess.TimeoutExpired:
        return None
    finally:
        docker("exec", CONTAINER, "rm", "-rf", out, timeout=120)


# --- What is known, and what is news ---


def merge_accounts(state: dict, found: dict, username: str, false_sites: set[str], now: str) -> dict:
    """The person's accounts after a run. A known account keeps when it was
    first seen; one unseen for STALE_DAYS, from a site that claims any name,
    or under another username, is forgotten."""
    cutoff = parse_iso(now) - timedelta(days=STALE_DAYS)
    accounts = {
        url: account
        for url, account in state.items()
        if account["site"] not in false_sites
        and account["username"] == username
        and (url in found or parse_iso(account["last_seen"]) >= cutoff)
    }
    for url, account in found.items():
        if account["site"] in false_sites:
            continue
        first_seen = accounts[url]["first_seen"] if url in accounts else now
        accounts[url] = {**account, "first_seen": first_seen, "last_seen": now}
    return accounts


def merge_breaches(state: dict, found: dict, now: str) -> dict:
    """Every breach ever listed for the address. One no longer listed stays:
    the person may have asked XposedOrNot to hide them, which hides them all."""
    breaches = dict(state)
    for name, breach in found.items():
        breaches[name] = {**breach, "first_seen": (state.get(name) or {}).get("first_seen", now)}
    return breaches


def remembered(history: dict[str, str], claimed: set[str], now: str) -> dict[str, str]:
    """{site: when it last claimed a made-up name}, forgetting the sites that
    have claimed none for STALE_DAYS."""
    cutoff = parse_iso(now) - timedelta(days=STALE_DAYS)
    kept = {site: seen for site, seen in history.items() if parse_iso(seen) >= cutoff}
    return {**kept, **dict.fromkeys(claimed, now)}


def untold(items: dict, told_until: str, key: str) -> list[dict]:
    """The items first seen after the person was last told, sorted by key."""
    since = parse_iso(told_until) if told_until else None
    fresh = [item for item in items.values() if since is None or parse_iso(item["first_seen"]) > since]
    return sorted(fresh, key=lambda item: item[key].lower())


def breach_line(breach: dict) -> str:
    when = f" ({breach['date'][:4]})" if breach["date"] else ""
    exposed = f": {', '.join(breach['exposed'])}" if breach["exposed"] else ""
    return f"{breach['name']}{when}{exposed}"


def message(person: Person, breaches: list[dict], accounts: list[dict], first: bool) -> tuple[str, str]:
    """The notice for one person, as plain text and as HTML. After the first
    one, "new" would mislead: a site that failed last week shows an old
    account, and XposedOrNot adds breaches long after they happened."""
    sections = []
    if breaches:
        count = f"{len(breaches)} data breach{'es' if len(breaches) != 1 else ''}"
        later = "" if first else " that earlier checks had not listed"
        heading = f"Your address {person.email} appears in {count}{later}"
        sections.append((f"{heading}:", [(breach_line(b), "") for b in breaches], [BREACHES_ADVICE, ATTRIBUTION]))
    if accounts:
        count = f"{len(accounts)} account{'s' if len(accounts) != 1 else ''} under the username {person.username}"
        heading = f"maigret found {count}" + ("" if first else " that earlier checks had not")
        sections.append((f"{heading}:", [(a["site"], a["url"]) for a in accounts], [ACCOUNTS_CAVEAT]))

    text, rich = [], []
    for heading, items, notes in sections:
        shown, hidden = items[:MAX_POSTED], len(items) - MAX_POSTED
        more = [f"...and {hidden} more."] if hidden > 0 else []
        text += [heading, *(f"- {label}: {url}" if url else f"- {label}" for label, url in shown), *more, *notes, ""]
        lis = "".join(
            f'<li>{html.escape(label)}: <a href="{html.escape(url, quote=True)}">{html.escape(url)}</a></li>'
            if url
            else f"<li>{html.escape(label)}</li>"
            for label, url in shown
        )
        rich.append(f"<p>{html.escape(heading)}</p><ul>{lis}</ul>")
        rich += [f"<p>{html.escape(line)}</p>" for line in [*more, *notes]]
    return "\n".join(text).strip(), "".join(rich)


# --- Files ---


def write_json(path, value):
    write_file_atomic(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    safe_chmod(0o600, path)


# --- Matrix ---


def room_for(token: str, rooms: dict, uid: str, user_id: str) -> str | None:
    """The person's conversation with the bot, created on first use; None when
    Matrix refuses to. "" for someone who left it, who is not followed into a
    new one: leaving is how they stop the messages."""
    room_id = (rooms.get(uid) or {}).get("room_id", "")
    if room_id:
        room = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}"
        status, member = matrix_api(token, "GET", f"{room}/state/m.room.member/{quote(user_id, safe='')}")
        if status == 200 and member.get("membership") in ("join", "invite"):
            return room_id
        if status == 200:
            log(f"{uid} left the weekly check's conversation; nothing is sent to them")
            return ""
    status, created = matrix_api(token, "POST", "/_matrix/client/v3/createRoom", {
        "preset": "private_chat",
        "is_direct": True,
        "name": ROOM_NAME,
        "topic": ROOM_TOPIC,
        "invite": [user_id],
    })  # fmt: skip
    if status != 200 or not created.get("room_id"):
        log_error(f"creating {uid}'s weekly check conversation answered {status} {created.get('errcode', '')}")
        return None
    rooms[uid] = {**(rooms.get(uid) or {}), "room_id": created["room_id"]}
    return created["room_id"]


def post(token: str, room_id: str, uid: str, text: str, rich: str) -> bool:
    path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/send/m.room.message/watch-{secrets.token_hex(8)}"
    status, answer = matrix_api(token, "PUT", path, {
        "msgtype": "m.notice",
        "body": text,
        "format": "org.matrix.custom.html",
        "formatted_body": rich,
    })  # fmt: skip
    if status != 200:
        log_error(f"sending {uid} their news answered {status} {answer.get('errcode', '')}")
    return status == 200


def tell(token: str, posts: dict[str, tuple[str, str]], rooms: dict, server_name: str, now: str) -> tuple[int, int]:
    """Sends each person their news as @assistant; returns how many were told,
    and for how many Matrix refused it."""
    told = refused = 0
    for uid, (text, rich) in posts.items():
        room_id = room_for(token, rooms, uid, f"@{uid}:{server_name}")
        if room_id == "":
            continue
        if room_id and post(token, room_id, uid, text, rich):
            rooms[uid]["told_until"] = now
            told += 1
        else:
            refused += 1
    return told, refused


# --- The run ---


def check_person(person: Person, previous: dict, false_sites: set[str], now: str) -> dict:
    """The person's record after this run. A check that failed keeps what was
    known from it."""
    record = {"uid": person.uid, "checked": now}
    found_breaches = breaches_of(person.email)
    time.sleep(XON_SPACING_S)
    if found_breaches is None:
        log_warn(f"XposedOrNot did not answer for {person.uid}; their breaches stay as they were")
        record["breaches"] = previous.get("breaches") or {}
    else:
        record["breaches"] = merge_breaches(previous.get("breaches") or {}, found_breaches, now)
    if not person.username:
        log(f"{person.uid}'s address has no part before the @ that maigret can search; only breaches are checked")
    found_accounts = scan(person.username, person.agent) if person.username else {}
    if found_accounts is None:
        log_warn(f"maigret could not search {person.uid}'s username; their accounts stay as they were")
        record["accounts"] = previous.get("accounts") or {}
    else:
        record["accounts"] = merge_accounts(previous.get("accounts") or {}, found_accounts, person.username,
                                            false_sites, now)  # fmt: skip
    return record


def drop_departed_records(watch_dir, everyone: list[Person]) -> None:
    """Deletes the record of whoever is no longer to be checked; an empty list
    deletes nothing. `everyone` includes those whose Matrix account does not
    answer this time: without their record, all of it would be news next week."""
    if not everyone:
        return
    kept = {ROOMS, FALSE_POSITIVES} | {f"{person.agent}.json" for person in everyone}
    for stale in watch_dir.glob("*.json"):
        if stale.name not in kept:
            stale.unlink()
            log(f"Deleted {stale.stem}'s record: they are no longer checked")


def run(dry_run: bool) -> None:
    server_name = f"chat.{get_env_value('HOST_NAME') or 'pi.lan'}"
    watch_dir = resolve_data_location_path() / "maigret" / "watch"
    everyone = household(assistant_people())
    if not dry_run:
        drop_departed_records(watch_dir, everyone)
    checked = [p for p in everyone if matrix_account_exists(f"@{p.uid}:{server_name}")]
    if not checked:
        log("Nobody with an email address has signed in to the chat yet; nothing to check")
        return

    now = now_iso()
    history = read_json(watch_dir / FALSE_POSITIVES, {})
    if any(person.username for person in checked):
        control = scan(f"zq{secrets.token_hex(6)}", "control")
        if control is None:
            die("the control search failed; nothing was checked")
        history = remembered(history, {account["site"] for account in control.values()}, now)
    false_sites = set(history)
    records = {
        person.uid: check_person(person, read_json(watch_dir / f"{person.agent}.json", {}), false_sites, now)
        for person in checked
    }

    rooms = read_json(watch_dir / ROOMS, {})
    posts = {}
    for person in checked:
        told_until = (rooms.get(person.uid) or {}).get("told_until", "")
        record = records[person.uid]
        breaches = untold(record["breaches"], told_until, "name")
        accounts = untold(record["accounts"], told_until, "site")
        if breaches or accounts:
            posts[person.uid] = message(person, breaches, accounts, first=not told_until)

    if dry_run:
        for uid, (text, _) in posts.items():
            print(f"--- to {uid}\n{text}\n")
        log(f"Dry run: {len(checked)} people checked, {len(posts)} would be told; nothing written")
        return

    watch_dir.mkdir(parents=True, exist_ok=True)
    safe_chmod(0o700, watch_dir)
    for person in checked:
        write_json(watch_dir / f"{person.agent}.json", records[person.uid])
    write_json(watch_dir / FALSE_POSITIVES, history)

    told = refused = 0
    if posts:
        password = read_env_value_from_file(OPENCLAW_ENV_FILE, MATRIX_PASSWORD)
        token = matrix_login(f"@{ASSISTANT_BOT_LOCALPART}:{server_name}", password, "maigret-watch") if password else ""
        if token:
            try:
                told, refused = tell(token, posts, rooms, server_name, now)
            finally:
                matrix_logout(token)
            write_json(watch_dir / ROOMS, rooms)
        else:
            log_error("the assistant's Matrix account could not sign in")
            refused = len(posts)
    fix_ownership(watch_dir.parent)
    log(f"Checked {len(checked)} people; {len(false_sites)} sites claim any name; told {told} of {len(posts)}")
    if refused:
        die(f"{refused} people did not get their news, which waits for the next run")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the messages instead of sending; write nothing")
    args = parser.parse_args()
    if not service_enabled("openclaw"):
        log("The assistant (openclaw) is off: nobody would send the reports")
        return
    for container in (CONTAINER, "pi-tuwunel"):
        if not container_is_running(container):
            log(f"{container} is not running; nothing to check")
            return
    root = resolve_data_location_path() / "maigret"
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".watch.lock"
    with open(lock_path, "a", encoding="utf-8") as lock:
        # Handed over at once: a root run that dies would otherwise leave a
        # lock the next manual run cannot open.
        fix_ownership(lock_path)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Another check is running; leaving it to finish")
            return
        run(args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
