#!/usr/bin/env python3
"""No script shows a credential on the command line of jq, sed or htpasswd, which any
local account can read in the process table. env is checked with them, because
`env NAME=value jq` shows what `NAME=value jq` hides.

A value is judged by where it comes from, since a password can sit in $url: a
variable is followed to what the script assigns to it, and a function's argument
to its callers, up to a name that says password, token, secret or key. Not seen:
a credential that no name on that way tells, one that goes through `shift` or
"$@", and any other command (curl's headers are in tests/stack-up-test.sh).
"""

import itertools
import re
import subprocess

from testlib import ROOT, check, finish

CREDENTIAL = re.compile(r"pass(word|wd|phrase)|secret|token|credential|cookie|[a-z]_?key|(^|_)pw(_|$)", re.I)
# The path of a credential's file is no secret, its content is.
PATH = re.compile(r"(file|dir|path)$", re.I)
# --arg, for a function that hands its arguments to jq.
COMMAND = re.compile(r"(?<![\w./$-])(?:jq|sed|htpasswd|env|--arg(?:json)?)(?=\s)")
CALL = re.compile(r"(?<![\w./$-])(\w+)(?=[ \t])")
# What a function answers is not what it was given, unless it only rewrites it.
REWRITES = re.compile(r"escape|quote|normali")
BLANK = re.compile(r"(?:[ \t]|\\\n)*")
VARIABLE = re.compile(r"\$\{?(\w+)")


def word_end(text, at):
    """Where the shell word starting at <at> ends."""
    quoted = False
    while at < len(text) and (quoted or text[at] not in " \t\n;|&()<>"):
        if text[at] == "\\":
            at += 2
        elif text.startswith("$(", at):
            at = command_end(text, at + 2)
        elif text[at] == "'" and not quoted:
            at = (text.find("'", at + 1) + 1) or len(text)
        else:
            quoted ^= text[at] == '"'
            at += 1
    return min(at, len(text))


def command_end(text, at):
    """Where the $( opened just before <at> closes."""
    while at < len(text) and text[at] != ")":
        at = command_end(text, at + 1) if text[at] == "(" else max(word_end(text, at), at + 1)
    return min(at + 1, len(text))


def words(text, at):
    """The words that follow <at> in the same command."""
    found = []
    while (start := BLANK.match(text, at).end()) < (at := word_end(text, start)):
        found.append(text[start:at])
    return found


def in_message(text, at):
    """Whether <at> is in a double-quoted text, as in `log "jq is missing"`. Read from
    the start of its line, where a quote opened on another line is not known."""
    place = text.rfind("\n", 0, at) + 1
    quoted = [False]
    while place < at:
        if text[place] == "\\":
            place += 1
        elif text.startswith("$(", place):
            quoted.append(False)
        elif text[place] == ")" and quoted[1:] and not quoted[-1]:
            quoted.pop()
        elif text[place] == '"':
            quoted[-1] = not quoted[-1]
        elif text[place] == "'" and not quoted[-1]:
            place = max(text.find("'", place + 1, at), place)
        place += 1
    return quoted[-1]


class Script:
    def __init__(self, name, text):
        self.name = name
        self.text = re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE)
        self.functions = [
            (found[1], found.start(), found.end())
            for found in re.finditer(r"^(\w+)\(\) *[{(]$.*?^[})]", self.text, re.MULTILINE | re.DOTALL)
        ]
        self.values = {}
        for found in re.finditer(r"(?<![\w$?&-])([A-Za-z_]\w*)=", self.text):
            value = self.text[found.end() : word_end(self.text, found.end())]
            if value not in ("", '""', "''"):
                self.values.setdefault(found[1], []).append((self.function(found.start()), value))

    def function(self, at):
        return next((name for name, start, end in self.functions if start <= at < end), None)


class Scripts:
    def __init__(self, scripts):
        self.scripts = scripts
        self.functions = {name for script in scripts for name, _, _ in script.functions}
        self.calls = {}
        for script in scripts:
            for name, given, at in self.called(script.text):
                self.calls.setdefault(name, []).append((given, script, script.function(at)))

    def called(self, text):
        """The scripts' functions <text> calls: name, arguments and place."""
        found = [call for call in CALL.finditer(text) if call[1] in self.functions]
        return [(call[1], words(text, call.end()), call.start()) for call in found]

    def origins(self, name, script, function):
        """What <name> can hold in <function>: words, each with its script and function."""
        if name.isdigit():
            calls = self.calls.get(function, [])
            return [(given[int(name) - 1], *caller) for given, *caller in calls if 0 < int(name) <= len(given)]
        values = script.values.get(name, [])
        own = [(owner, value) for owner, value in values if owner == function]
        return [(value, script, owner) for owner, value in own or values]

    def trace(self, word, script, function, read=False, seen=()):
        """The names a credential goes through to get into <word>, or None.
        <read>: the word belongs to a command whose output is kept."""
        word = re.sub(r"\$\(\(.*?\)\)", "", word)
        while (start := word.find("$(")) >= 0:
            end = command_end(word, start + 2)
            command = word[start + 2 : end - 1]
            word = word[:start] + word[end:]
            asked = [given for name, given, _ in self.called(command) if not REWRITES.search(name)]
            for argument in filter(VARIABLE.search, itertools.chain(*asked)):
                command = command.replace(argument, "")
            if CREDENTIAL.search(VARIABLE.sub("", command)):
                return [f"$({' '.join(command.split())[:60]})"]
            if way := self.trace(command, script, function, True, seen):
                return way
        if read and "/" in word and CREDENTIAL.search(word):
            return [word]
        if not word.startswith('"'):
            word = re.sub(r"'[^']*'", "", word)
        for name in VARIABLE.findall(word):
            origins = self.origins(name, script, function)
            # Text written in a public repository is no credential.
            if not read and origins and all("$" not in value for value, *_ in origins):
                continue
            if CREDENTIAL.search(name) and (read or not PATH.search(name)):
                return [name]
            step = (script.name, function, name)
            for origin in origins if step not in seen else ():
                if way := self.trace(*origin, read, (*seen, step)):
                    return [name, *way]
        return None

    def exposed(self):
        """Each word of those commands that shows a credential."""
        for script in self.scripts:
            commands = [at for at in COMMAND.finditer(script.text) if not in_message(script.text, at.start())]
            shown = [(word, script.function(at.start())) for at in commands for word in words(script.text, at.end())]
            for word, function in dict.fromkeys(shown):
                if way := self.trace(word, script, function):
                    yield f"{script.name}: {function or 'main'}: {' '.join(word.split())[:70]} <- {' <- '.join(way)}"


def tracked_scripts():
    listed = subprocess.run(
        ["git", "ls-files", "*.sh", "scripts/pi-pcloud", ":!tests", ":!.claude"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )  # fmt: skip
    return Scripts([Script(name, (ROOT / name).read_text(encoding="utf-8")) for name in listed.stdout.split()])


def shown(text):
    return list(Scripts([Script("x.sh", text)]).exposed())


CREDENTIALS = {
    "a password": 'jq -n --arg p "$password" "$filter"',
    "one on a continued line": 'jq -n \\\n    --arg user "$user" \\\n    --arg p "${PASSWORD}" "$filter"',
    "one read in place": 'jq -n --arg p "$(get_env_value SMTP_PASSWORD)" "$filter"',
    "one in the filter": 'jq ".p = \\"a; $password\\"" "$config"',
    "one in a URL": 'url="ntfy://me:${NTFY_PASSWORD}@ntfy"\njq -n --arg url "$url" "$filter"',
    "one read from a file": 'file="$data/secrets/llm"\nvalue="$(cat "$file")"\njq -n --arg v "$value" "$filter"',
    "one already in JSON": 'body="$(printf \'{"p":"%s"}\' "$password")"\njq -n --argjson body "$body" "$filter"',
    "one a function hands to jq": 'apply tab --arg k "$(get_env_value BOOKS_API_KEY)" "$filter"',
    "one a function is given": 'set_it() {\n    sed "s|x|$2|" f\n}\nset_it X "$(generate_secret)"',
    "one another function fills in": 'send() {\n    local password=""\n    ask\n    jq -n --arg p "$password" .\n}',
    "one after quotes": 'tr -d \'"\' <"$f" | grep "\\"x$" | jq --arg p "$password" . | tr "a" "b"',
    "one in sed's script": 'sed -e "s|__X__|$COOKIE_SECRET|g" "$template"',
    "one escaped for it": 'sed_escape() {\n    printf "%s" "$1"\n}\nsed "s|x|$(sed_escape "$COOKIE_SECRET")|" f',
    "one to hash": 'hash="$(htpasswd -nbBC 10 "" "$password" | cut -d: -f2)"',
    "one given to env": 'env P="$password" jq -n "$filter"',
}
for what, text in CREDENTIALS.items():
    check(shown(text), f"{what} is found: {text!r}")

ORDINARY = {
    "a password in jq's environment": "P=\"$password\" jq -n '{p: $ENV.P}'",
    "one on its stdin": "printf '%s' \"$password\" | jq -Rs .",
    "one rendered by lib.sh": 'render_template "$template" __X__ "$api_key"',
    "a name": 'user="$(get_env_value ADMIN_USER)"\njq -n --arg u "$user" "$filter"',
    "the name of a key": 'API_KEY_NAME="pi-web"\njq -n --arg name "$API_KEY_NAME" "$filter"',
    "a number": 'jq -n --argjson margin "$((API_KEY_RENEW_DAYS * 86400))" "$filter"',
    "a file": 'sed -n 1p "$secret_file"',
    "what an API answers": 'ask() {\n    curl "$1"\n}\nid="$(ask "$url?token=$token")"\njq -n --arg id "$id" .',
    "a comment": '# jq -n --arg p "$password"',
    "a message that names jq": 'log "install jq first"\nsign_in "$password" "$url"',
    "one that names a file": 'log "Rendered the env to $file"\n[ -n "$(read_value "$file" API_TOKEN)" ]',
}
for what, text in ORDINARY.items():
    check(not shown(text), f"{what} is not reported: {shown(text)}")

tracked = tracked_scripts()
check(len(tracked.scripts) > 50, f"the scripts are found: {len(tracked.scripts)}")
exposed = list(tracked.exposed())
remedy = "a credential is on a command line; use `NAME=value jq ... $ENV.NAME`, or render_template:"
check(not exposed, "\n    ".join([remedy, *exposed]))
finish()
