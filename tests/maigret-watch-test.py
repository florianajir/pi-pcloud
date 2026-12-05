#!/usr/bin/env python3
"""The parts of scripts/maigret-watch.py that decide what a person is told:
reading XposedOrNot's answer and maigret's report, keeping the history, and
what the message contains. No XposedOrNot, maigret or Matrix is needed: those
calls are not exercised here."""

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("maigret_watch", ROOT / "scripts" / "maigret-watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

failures = []


def check(condition, message):
    if not condition:
        failures.append(message)
        print(f"  FAIL {message}")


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


def main():
    for test in (test_household, test_parse_breaches, test_claimed_accounts, test_merge_and_news,
                 test_false_positive_memory, test_message):  # fmt: skip
        test()
    if failures:
        print(f"maigret-watch-test: {len(failures)} failed")
        sys.exit(1)
    print("maigret-watch-test: all passed")


if __name__ == "__main__":
    main()
