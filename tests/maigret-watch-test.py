#!/usr/bin/env python3
"""The parts of scripts/maigret-watch.py that decide what a person is told:
reading XposedOrNot's answer and maigret's report, keeping the history, and
what the message contains. And how a run whose news Matrix refuses ends. No
XposedOrNot, maigret or Matrix is needed: stand-ins answer for them."""

import json
import tempfile
from pathlib import Path
from unittest import mock

from testlib import check, exit_and_stderr, finish, load_script

watch = load_script("maigret-watch.py")


def ndjson_line(site, url, username, status="Claimed", similar=False, ids=None):
    return json.dumps({
        "sitename": site,
        "url_user": url,
        "username": username,
        "is_similar": similar,
        "status": {"status": status, "ids": ids or {}, "tags": ["status-tag"]},
        "site": {"tags": ["coding", "us"]},
    })  # fmt: skip


def person(email="alice.k+news@example.org"):
    return watch.Person(uid="alice", agent="alice", name="Alice", email=email)


def test_household():
    print("who is checked, under which username")
    people = watch.household([
        {"id": "alice", "agent": "alice", "name": "Alice", "email": " Alice.K+News@Example.org "},
        {"id": "bob", "agent": "bob", "name": "", "email": ""},
    ])  # fmt: skip
    check([p.uid for p in people] == ["alice"], f"only people with an email address: {[p.uid for p in people]}")
    check(people[0].email == "alice.k+news@example.org", f"the address is trimmed and lowercased: {people[0].email}")
    check(people[0].username == "alice.k", f"the username is the local part without its +tag: {people[0].username}")
    check(person("-rf@example.org").username == "", "a local part that reads as an option is not searched")
    check(person("a b@example.org").username == "", "a local part maigret cannot take is not searched")


def test_parse_breaches():
    print("reading XposedOrNot's answer")
    found = watch.parse_breaches({
        "status": "success",
        "breaches": [["Example", "Other"]],
        "breach_details": [
            {"name": "Example", "breach_date": "2021-03-04T00:00:00", "exposed_data": ["Email addresses", "Genders"],
             "description": "ignored", "records_exposed": 12},
            {"name": "Other", "breach_date": "", "exposed_data": []},
            {"name": ""},
        ],
    })  # fmt: skip
    check(sorted(found) == ["Example", "Other"], f"every named breach is kept: {sorted(found or {})}")
    check(found["Example"] == {"name": "Example", "date": "2021-03-04", "exposed": ["Email addresses", "Genders"]},
          f"name, date and what was exposed, nothing else: {found['Example']}")  # fmt: skip
    check(watch.parse_breaches({"Error": "Not found", "email": None}) == {}, "not found is a clean result")
    check(watch.parse_breaches({"status": "failed"}) is None, "a failed lookup is an error, not a clean result")
    check(watch.parse_breaches({"detail": "rate limited"}) is None, "an unknown answer is an error")


def test_claimed_accounts():
    print("reading maigret's ndjson report")
    report = "\n".join([
        ndjson_line("GitHub", "https://github.com/alice", "alice", ids={"fullname": "Alice Example", "bio": "ignore"}),
        ndjson_line("Lookalike", "https://example.com/alice1", "alice", similar=True),
        ndjson_line("Forum", "https://forum.example/u/alice", "alice", status="Available"),
        ndjson_line("NoScheme", "javascript:alert(1)", "alice"),
        "not json",
        "",
    ])  # fmt: skip
    accounts = watch.claimed_accounts(report)
    check(list(accounts) == ["https://github.com/alice"], f"only the claimed, non-similar http account: {accounts}")
    github = accounts.get("https://github.com/alice", {})
    check(set(github) == {"site", "url", "username"}, f"no extracted profile data is kept: {sorted(github)}")


def test_merge_and_news():
    print("what is known, and what is news")
    first, second, late = "2026-12-06T10:00:00Z", "2026-12-13T10:00:00Z", "2027-03-01T10:00:00Z"
    github = {"site": "GitHub", "url": "https://github.com/alice", "username": "alice"}
    liar = {"site": "Liar", "url": "https://liar.example/alice", "username": "alice"}
    found = {github["url"]: github, liar["url"]: liar}
    accounts = watch.merge_accounts({}, found, "alice", {"Liar"}, first)
    check(list(accounts) == [github["url"]], "a site that claims any name is dropped")
    check(accounts[github["url"]]["first_seen"] == first, "a new account is first seen now")
    check(len(watch.untold(accounts, "", "site")) == 1, "a person never told gets the whole inventory")
    forum = {"site": "Forum", "url": "https://forum.example/u/alice", "username": "alice"}
    accounts = watch.merge_accounts(accounts, {github["url"]: github, forum["url"]: forum}, "alice", set(), second)
    check(accounts[github["url"]]["first_seen"] == first, "a known account keeps when it was first seen")
    news = watch.untold(accounts, first, "site")
    check([a["site"] for a in news] == ["Forum"], f"only what is newer than the last message is news: {news}")
    accounts = watch.merge_accounts(accounts, {}, "alice", set(), second)
    check(len(accounts) == 2, "an account missing from one run is not dropped")
    check(watch.merge_accounts(accounts, {}, "alice", set(), late) == {}, "accounts unseen for STALE_DAYS go")
    check(watch.merge_accounts(accounts, {}, "alice.k", set(), second) == {}, "another username's accounts go")

    example = {"name": "Example", "date": "2021-03-04", "exposed": ["Genders"]}
    breaches = watch.merge_breaches({}, {"Example": example}, first)
    check(breaches["Example"]["first_seen"] == first, "a new breach is first seen now")
    breaches = watch.merge_breaches(breaches, {}, second)
    check("Example" in breaches, "a breach no longer listed is kept: the person may have hidden them all")
    breaches = watch.merge_breaches(breaches, {"Example": example, "Later": {**example, "name": "Later"}}, second)
    check(breaches["Example"]["first_seen"] == first, "a known breach keeps when it was first seen")
    check([b["name"] for b in watch.untold(breaches, first, "name")] == ["Later"], "only the new breach is news")


def test_false_positive_memory():
    print("sites that claim made-up names")
    week1, week2, later = "2026-12-06T10:00:00Z", "2026-12-13T10:00:00Z", "2027-03-01T10:00:00Z"
    history = watch.remembered({}, {"Flaky", "Liar"}, week1)
    history = watch.remembered(history, {"Liar"}, week2)
    check(set(history) == {"Flaky", "Liar"}, f"a site that claimed a made-up name once stays suspect: {history}")
    check(history["Flaky"] == week1, "a site keeps when it last claimed one")
    history = watch.remembered(history, set(), later)
    check(history == {}, f"a site quiet for STALE_DAYS is trusted again: {history}")


def test_message():
    print("the message")
    seen = "2026-12-06T10:00:00Z"
    breach = {"name": "Example", "date": "2021-03-04", "exposed": ["Email addresses", "Genders"], "first_seen": seen}
    account = {"site": "Odd<script>", "url": "https://example.com/?a=1&b=<script>", "username": "alice.k",
               "first_seen": seen}  # fmt: skip
    text, rich = watch.message(person(), [breach], [account], first=True)
    check("appears in 1 data breach:" in text, f"a first message is an inventory: {text}")
    check("- Example (2021): Email addresses, Genders" in text, f"a breach names its year and what leaked: {text}")
    check("under the username alice.k:" in text, f"the accounts name the username searched: {text}")
    check(watch.ATTRIBUTION in text and watch.ATTRIBUTION in rich, "XposedOrNot is credited, as its terms ask")
    check(watch.ACCOUNTS_CAVEAT in text, "the accounts come with the caveat that a username is shared")
    check("<script>" not in rich and "&amp;" in rich, "the HTML message escapes what sites return")
    later, _ = watch.message(person("alice@example.org"), [breach], [], first=False)
    check("earlier checks had not listed" in later and "new" not in later, f"later messages claim nothing new: {later}")
    check("username" not in later, "a message with no account says nothing about accounts")
    many = [{**account, "site": f"Site{i:02}", "url": f"https://example.com/{i}"} for i in range(watch.MAX_POSTED + 5)]
    text, _ = watch.message(person(), [], many, first=True)
    check(text.count("https://example.com/") == watch.MAX_POSTED, "a long inventory is cut in the message")
    check("and 5 more" in text, "the message says how many were left out")


def test_departed_records():
    print("whose record is deleted")
    records = {"alice.json", "bob.json", watch.ROOMS, watch.FALSE_POSITIVES}

    def left_after(uid, **options):
        """The files left by a run for this one person, who has no Matrix account."""
        with (
            tempfile.TemporaryDirectory() as work,
            mock.patch.multiple(
                watch,
                assistant_people=lambda: [{"id": uid, "agent": uid, "email": f"{uid}@example.org"}],
                matrix_account_exists=lambda _user_id: False,
                get_env_value=lambda _key: "test.local",
                resolve_data_location_path=lambda: Path(work),
            ),
        ):
            watch_dir = Path(work) / "maigret" / "watch"
            watch_dir.mkdir(parents=True)
            for name in records:
                (watch_dir / name).write_text("{}", encoding="utf-8")
            watch.run(**{"dry_run": False, **options})
            return {file.name for file in watch_dir.iterdir()}

    left = left_after("alice")
    check(left == records - {"bob.json"}, f"that of someone who left the household, nobody else's: {sorted(left)}")
    check(left_after("admin") == records, "nobody's when LLDAP's administrator is all that is left of it")
    check(left_after("alice", dry_run=True) == records, "nobody's in a dry run")


def test_delivery():
    """A whole run with a breach to tell alice and bob about, bob's messages
    being refused, or his conversation, or the bot's own sign-in."""
    everyone = [watch.Person(uid=uid, agent=uid, name=uid, email=f"@{uid}") for uid in ("alice", "bob")]

    def run(token="token", refused="", left=""):
        def matrix_api(_token, method, path, body=None):
            if path.endswith("/createRoom"):
                uid = body["invite"][0].split(":")[0][1:]
                return (403, {"errcode": "M_FORBIDDEN"}) if refused == f"room {uid}" else (200, {"room_id": f"!{uid}"})
            if "/state/m.room.member/" in path:
                return 200, {"membership": "leave" if left and left in path else "join"}
            return (403, {"errcode": "M_FORBIDDEN"}) if refused == "message bob" and "bob" in path else (200, {})

        with (
            tempfile.TemporaryDirectory() as work,
            mock.patch.multiple(
                watch,
                XON_SPACING_S=0,
                household=lambda _people: everyone,
                assistant_people=list,
                matrix_account_exists=lambda _user_id: True,
                get_env_value=lambda _key: "test.local",
                read_env_value_from_file=lambda *_args: "unused",
                resolve_data_location_path=lambda: Path(work),
                fix_ownership=lambda _path: None,
                breaches_of=lambda _email: {"Leak": {"name": "Leak"}},
                message=lambda *_args, **_kwargs: ("news", "<p>news</p>"),
                matrix_login=lambda *_args: token,
                matrix_logout=lambda _token: None,
                matrix_api=matrix_api,
            ),
        ):
            watch_dir = Path(work) / "maigret" / "watch"
            if left:
                watch_dir.mkdir(parents=True)
                (watch_dir / watch.ROOMS).write_text(json.dumps({left: {"room_id": f"!{left}"}}), encoding="utf-8")
            status, stderr = exit_and_stderr(lambda: watch.run(dry_run=False))
            told = {uid for uid, room in watch.read_json(watch_dir / watch.ROOMS, {}).items() if "told_until" in room}
            recorded = (watch_dir / "alice.json").exists()
        return status, told, recorded, stderr

    status, told, _, stderr = run()
    check(status == 0 and told == {"alice", "bob"}, f"everyone gets their news: exit {status}, {told}, {stderr}")
    status, told, _, stderr = run(left="bob")
    check(status == 0 and told == {"alice"}, f"someone who left is not a failure: exit {status}, {told}, {stderr}")
    for refused in ("message bob", "room bob"):
        status, told, _, stderr = run(refused=refused)
        check(status == 1 and told == {"alice"}, f"{refused} refused fails the run, alice told: exit {status}, {told}")
        check("ERROR" in stderr and "bob" in stderr and "403" in stderr, f"  and says so: {stderr}")
    status, told, recorded, _ = run(token="")
    check(status == 1 and not told and recorded, f"a bot that cannot sign in too, its findings kept: exit {status}")


def main():
    for test in (test_household, test_parse_breaches, test_claimed_accounts, test_merge_and_news,
                 test_false_positive_memory, test_message, test_departed_records, test_delivery):  # fmt: skip
        test()
    finish()


if __name__ == "__main__":
    main()
