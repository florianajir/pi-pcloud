#!/usr/bin/env python3
"""Beszel's hub on the running stack, once its hook has run: its agent is
connected, and it offers sign-in through Authelia.

The agent's health check cannot say the first: it passes on an attempt to
connect. The hook only warns when it could not set the second.
"""

from testlib import check, finish, load_script, wait_until

bootstrap = load_script("beszel-agent-bootstrap.py")

# The hub marks a system up at its first metrics, seconds after it connects.
CONNECT_TIMEOUT_S = 90


def main():
    email, password = bootstrap.get_env_value("EMAIL"), bootstrap.get_env_value("PASSWORD")
    hub = bootstrap.Hub(bootstrap.login("_superusers", email, password))

    def statuses():
        return [system.get("status") for system in hub.records("systems")]

    # One: an agent handed another token registers a second system.
    connected = wait_until(lambda: statuses() == ["up"], CONNECT_TIMEOUT_S)
    check(connected, f"the hub has one system, and it is up: {statuses()}")

    methods = hub.get("/api/collections/users/auth-methods")
    check(bootstrap.has_expected_oidc_provider(methods), "the hub offers sign-in through Authelia")

    finish()


if __name__ == "__main__":
    main()
