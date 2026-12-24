#!/usr/bin/env python3
"""Beszel's hub on the running stack, once its hook has run: its agent is
connected, it notifies through ntfy, and its admin has the threshold alerts.

The agent's health check cannot say the first: it passes on an attempt to
connect.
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

    # Whether, not which: a webhook carries ntfy's password.
    notified = [
        any(webhook.startswith("ntfy://beszel:") for webhook in person["settings"].get("webhooks") or [])
        for person in hub.records("user_settings")
    ]
    check(notified and all(notified), f"the hub notifies its admin through ntfy: {notified}")

    wanted = bootstrap.resource_alerts()
    for user_id in bootstrap.admin_ids(hub):
        alerts = {
            alert["name"]: {"value": alert["value"], "min": alert["min"]}
            for alert in hub.records("alerts", filter=f"user='{user_id}'")
        }
        check(alerts == wanted, f"an admin has the threshold alerts: {alerts}, not {wanted}")

    finish()


if __name__ == "__main__":
    main()
