"""What CI starts and when it is ready, computed from the compose files.

Usage: ci-profiles.py <group>...   two lines per group (all, assistant or others),
                                   as GITHUB_ENV takes them:
  COMPOSE_PROFILES=<profile>,...   what starts the group
  AFTER_HOOKS=<service> ...        those of its services that are ready only once
                                   their post-start hook has run

Reads `docker compose -f compose.yaml -f compose.test.yaml config --format json`
on stdin — rendered with every profile enabled, so each service is present with
its merged `profiles` — and picks everything CI can run, or the half of it a
group names: a pull request boots `assistant` and `others` side by side, main and
Dependabot's boot `all` at once.

Computed rather than maintained: the workflow used to carry the list by hand,
and a hand-written list is how a newly added optional service ends up never
started in CI with nothing to report it.

`docker compose config` inlines the contents of every env_file, so its output is
a secret. Only service names, profile names and one label are read out of it, and
only names are ever printed.
"""

import json
import sys

# What compose.test.yaml marks a service with when a runner cannot run it: real
# credentials, /dev/net/tun, a physical parent interface, gigabytes of weights.
CI_EXCLUDED = "ci-excluded"

# The label compose.test.yaml gives a service that exits or stays unhealthy until
# its post-start hook has run, which `up --wait` would wait for in vain.
AFTER_HOOKS = "pi-pcloud.ci-ready-after-hooks"

# The catch-all every optional service carries. Never selected: passing it would
# re-enable precisely the ci-excluded ones, since compose merges profile lists
# across files rather than replacing them.
CATCH_ALL = "all"

# A floor, not a non-empty check: a render that half-breaks still yields
# *something*, and CI would then start the core services only while every check
# downstream passed. Raise it when the stack grows well past it, and never lower
# one to make a failure go away.
MIN_PROFILES = 15

# The assistant and what its checks act on, plus n8n, whose Google Drive import
# is checked against the same Paperless. Whatever else these profiles start comes
# with them, and every service they leave out is in `others`, so a new one is
# booted without being listed here.
ASSISTANT = {
    "forgejo",
    "immich-machine-learning",
    "immich-server",
    "n8n",
    "n8n-runners",
    "nextcloud",
    "openclaw",
    "paperless",
}

# In both groups: each has metrics tests/prometheus-targets.py checks.
SHARED = {"prometheus"}


def selector(service, profiles):
    """The one profile CI passes to start `service`, or None if it has no own."""
    if service in profiles:
        return service
    for profile in profiles:
        if profile not in (CATCH_ALL, CI_EXCLUDED):
            return profile
    return None


def group_services(group, selected, profiles_of):
    """The optional services of `group`, out of {service: the profile CI asks for it with}."""
    assistant = {name for name in selected if ASSISTANT & set(profiles_of[name])}
    return {
        "all": set(selected),
        "assistant": assistant | SHARED,
        "others": set(selected) - assistant,
    }[group]


def main():
    groups = sys.argv[1:]
    if not groups or not set(groups) <= {"all", "assistant", "others"}:
        print("usage: ci-profiles.py <all|assistant|others>...", file=sys.stderr)
        return 2
    services = json.load(sys.stdin).get("services") or {}
    profiles_of = {name: list(service.get("profiles") or []) for name, service in services.items()}

    excluded = {name for name, profiles in profiles_of.items() if CI_EXCLUDED in profiles}

    # Core services carry no profile at all and start unconditionally.
    core = {name for name, profiles in profiles_of.items() if not profiles}
    selected = {}
    problems = []
    for name, profiles in sorted(profiles_of.items()):
        if name in excluded | core:
            continue
        chosen = selector(name, profiles)
        if chosen is None:
            problems.append(f"{name} carries only '{CATCH_ALL}', so CI cannot ask for it on its own")
            continue
        selected[name] = chosen

    # A profile is a set, not a service: enabling one starts *every* service
    # carrying it. This is the failure that shipped once — gluetun listed
    # `shelfmark` among its profiles, so asking for the book search also started
    # the VPN container CI has no credentials for, and the run died six minutes
    # later on an unhealthy container instead of here.
    for name in sorted(excluded):
        for profile in profiles_of[name]:
            enabled_for = [service for service, chosen in selected.items() if chosen == profile]
            if enabled_for:
                problems.append(
                    f"{name} is ci-excluded but carries profile '{profile}', "
                    f"which CI enables for {', '.join(enabled_for)}"
                )

    count = len(set(selected.values()))
    if count < MIN_PROFILES and not problems:
        problems.append(f"only {count} profiles selected, expected at least {MIN_PROFILES}")

    # A renamed service would otherwise move to the other group, away from the
    # checks that need it here.
    if not problems:
        missing = sorted((ASSISTANT | SHARED) - set(selected))
        problems += [f"{name} is in a group but CI does not start it" for name in missing]

    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1

    after_hooks = {name for name, service in services.items() if AFTER_HOOKS in (service.get("labels") or {})}
    for group in groups:
        started = group_services(group, selected, profiles_of)
        print(f"COMPOSE_PROFILES={','.join(sorted({selected[name] for name in started}))}")
        print(f"AFTER_HOOKS={' '.join(sorted(after_hooks & (started | core)))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
