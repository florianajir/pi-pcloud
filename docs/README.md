# Documentation

## Getting started

| | |
|---|---|
| **[Installation](INSTALLATION.md)** | Prerequisites, the guided installer, manual install, first login |
| **[Configuration](CONFIGURATION.md)** | Every `.env` variable, choosing which services run, rotating passwords |
| **[People](PEOPLE.md)** | Adding someone, closing one of their services, removing them |
| **[Commands](COMMANDS.md)** | The `pi-pcloud` command and every `make` target |

## How it works

| | |
|---|---|
| **[Architecture](ARCHITECTURE.md)** | What each service is for, where the data lives, how CPU and memory are rationed |
| **[Security](SECURITY.md)** | Login flows, OIDC clients, per-service protection, secrets, sessions |
| **[Networking](NETWORKING.md)** | The DNS pipeline, Docker networks, exposed ports, IPv6, Cloudflare records |
| **[Automation with AI](adr/0001-separate-repository-automation-from-production-operations.md)** | Why repository automation and production operations share nothing (decision record) |

## Using it

| | |
|---|---|
| **[VPN](TAILSCALE.md)** | Connecting devices, exit node, MagicDNS, managing nodes |
| **[Monitoring](MONITORING.md)** | Beszel, Uptime Kuma, Prometheus, ntfy topics and alerts |
| **[Backups & restore](BACKUP.md)** | What a snapshot holds, the recovery kit, rebuilding on new hardware |
| **[Email](EMAIL.md)** | SMTP setup and which service sends what |
| **[AI](AI.md)** | The family assistant and its tools, the local model, the gateway, speech in and out, the host-status tool |
| **[Postgres upgrades](POSTGRES-UPGRADE.md)** | Moving the shared cluster to a new major: the cutover, verification, rollback |

## When something breaks

**[Troubleshooting](TROUBLESHOOTING.md)** — startup, access, DNS, VPN, calls, streaming, books and audiobooks, music, email, monitoring and AI, in one place.

---

Contributing to the project itself? See [CONTRIBUTING.md](../CONTRIBUTING.md) and [AGENTS.md](../AGENTS.md), and [Claude on GitHub](CLAUDE-AUTOMATION.md) for the workflow that answers issues and failed bumps. Reporting a vulnerability? See the [security policy](../.github/SECURITY.md).
