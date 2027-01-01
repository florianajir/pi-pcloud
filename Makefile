.PHONY: help install install-system uninstall pg-upgrade start stop restart update update-images status logs doctor preflight check-env test smoke authelia-check hub-check maigret-check qbittorrent-check kapowarr-check yubal-check gluetun-check headscale-check speech-check agentgateway-check openclaw-check lint services enable disable config people headscale-register headscale-reset rotate-password rotate-password-full rotate-secret check-secrets recovery-kit api-keys

MAKEFLAGS += --no-print-directory

UNIT         := pi-pcloud.service
WATCH_UNIT   := pi-pcloud-authelia-ntfy.service
COMPOSE      := docker compose

# Empty when make already runs as root: root-only images often ship without a
# sudo binary at all (install.sh applies the same rule to its own commands).
SUDO         := $(if $(filter 0,$(shell id -u)),,sudo)

# A second word on the command line is an argument, not a target: `make enable
# kavita` reads better than `make enable s=kavita`, and the pi-pcloud command
# can then pass its own arguments straight through. The stub rule keeps make
# from trying to build that word as a goal; s=<service> still works.
ifneq (,$(filter enable disable headscale-register,$(firstword $(MAKECMDGOALS))))
GOAL_ARG := $(word 2,$(MAKECMDGOALS))
# Refused while parsing: a third word has no rule, and make would only say so
# after the first goal's recipe had already run.
ifneq (,$(word 3,$(MAKECMDGOALS)))
$(error $(firstword $(MAKECMDGOALS)) takes one argument, got: $(wordlist 2,$(words $(MAKECMDGOALS)),$(MAKECMDGOALS)))
endif
ifneq (,$(GOAL_ARG))
$(eval $(GOAL_ARG):;@:)
endif
endif
SERVICE       := $(if $(s),$(s),$(GOAL_ARG))
HEADSCALE_KEY := $(GOAL_ARG)

# Generated from the `## ` comment on each target, so a new target cannot be
# missing from it: `## <args> | text` prints the arguments beside the name.
help: ## This help
	@echo "Commands:"
	@awk '/^[a-z][a-z0-9-]*:.*## / { \
		name = $$1; sub(/:.*/, "", name); \
		text = $$0; sub(/^[^#]*## /, "", text); \
		bar = index(text, " | "); \
		if (bar) { name = name " " substr(text, 1, bar - 1); text = substr(text, bar + 3) } \
		printf "  %-28s %s\n", name, text \
	}' $(firstword $(MAKEFILE_LIST))

install: check-env install-system ## Install & enable systemd unit, start stack and initialize
	@if [ "$(SKIP_START)" = "1" ]; then \
		echo "⏭️  SKIP_START=1 set; not starting stack"; \
	else \
		$(MAKE) start; \
	fi
	@echo "✅ Installation complete"

install-system: check-env ## Re-apply the host files only (sysctl, kernel modules, swap, kernel command line, /etc/hosts, units, command)
	@sh scripts/install-system.sh

uninstall: ## Remove the stack, its databases, its volumes and every host file; the media libraries are kept (asks first)
	@sh scripts/uninstall.sh

start: ## Start stack
	@echo "🚀 Starting pi-pcloud stack..."
	$(SUDO) systemctl start $(UNIT)
	@echo "✅ Stack started"

stop: ## Stop stack
	@echo "🛑 Stopping pi-pcloud stack..."
	$(COMPOSE) down --remove-orphans
	$(SUDO) systemctl stop $(UNIT) 2>/dev/null || true
	@echo "✅ Stack stopped"

restart: stop start ## Restart stack

update: ## [ref=main] | Move to the latest release (or main's tip), pull its images, rebuild, apply in place
	@sh scripts/update.sh "$(ref)"

update-images: ## Images only: pull, rebuild, recreate just what moved
	@sh scripts/update.sh --images

status: ## Show systemd status
	@echo "📊 Status"
	$(SUDO) systemctl status $(UNIT) --no-pager -l
	-$(SUDO) systemctl status $(WATCH_UNIT) --no-pager -l

logs: ## Follow compose logs
	@echo "📝 Logs (Ctrl+C to exit)"
	$(COMPOSE) logs -f --tail=100

# Optional services are toggled through Docker Compose profiles: every optional
# service carries a profile named after itself (plus the catch-all "all"), and
# COMPOSE_PROFILES in .env selects which run. All the logic (enabled-ness
# computation, .env rewriting, the per-service pre-start/bootstrap hooks and
# the interactive checklist) lives in scripts/services.sh — these targets are
# thin wrappers around it.
services: ## List optional services and whether each is enabled
	@sh scripts/services.sh list

enable: ## <name> | Enable an optional service (updates COMPOSE_PROFILES, starts it, runs its init hooks)
	@sh scripts/services.sh enable "$(SERVICE)"

disable: ## <name> | Disable an optional service (updates COMPOSE_PROFILES, stops it)
	@sh scripts/services.sh disable "$(SERVICE)"

config: ## Interactive checklist to choose which services run
	@sh scripts/services.sh config

doctor: ## Report anything outside its threshold (disk, RAM, temp, containers, backups)
	@sh scripts/doctor.sh

check-env: ## Validate required .env variables
	@sh scripts/check-env.sh

# Same suites CI runs. Every test works on a temporary copy - and compose-test
# renders with --no-interpolate, so not even .env is read - so this touches
# neither .env nor the host.
test: ## Run the test suites against temporary copies (no host changes)
	@sh tests/install-test.sh
	@sh tests/check-env-test.sh
	@sh tests/lib-test.sh
	@python3 tests/docker-curl-test.py
	@python3 tests/argv-credentials-test.py
	@sh tests/cli-test.sh
	@sh tests/services-test.sh
	@sh tests/ram-usage-test.sh
	@sh tests/stack-up-test.sh
	@python3 tests/bind-sources-test.py
	@sh tests/changed-services-test.sh
	@sh tests/update-test.sh
	@sh tests/install-system-test.sh
	@sh tests/operator-commands-test.sh
	@sh tests/uptime-kuma-watchdog-test.sh
	@sh tests/wan-allowlist-sync-test.sh
	@sh tests/ntfy-pre-start-test.sh
	@python3 tests/llama-cpp-pre-start-test.py
	@sh tests/backrest-pre-start-test.sh
	@sh tests/backrest-env-snapshot-test.sh
	@sh tests/sqlite-backup-test.sh
	@sh tests/backrest-entrypoint-test.sh
	@sh tests/recovery-kit-test.sh
	@sh tests/headscale-pre-start-test.sh
	@sh tests/headscale-init-test.sh
	@python3 tests/headscale-policy-bootstrap-test.py
	@sh tests/postgres-bootstrap-test.sh
	@sh tests/pihole-bootstrap-test.sh
	@sh tests/prowlarr-bootstrap-test.sh
	@sh tests/qbittorrent-bootstrap-test.sh
	@sh tests/open-webui-bootstrap-test.sh
	@sh tests/changedetection-bootstrap-test.sh
	@sh tests/forgejo-oidc-bootstrap-test.sh
	@sh tests/audiobookshelf-bootstrap-test.sh
	@sh tests/shelfmark-settings-bootstrap-test.sh
	@sh tests/kavita-bootstrap-test.sh
	@sh tests/homepage-widgets-bootstrap-test.sh
	@sh tests/authelia-pre-start-test.sh
	@sh tests/authelia-ntfy-watch-test.sh
	@sh tests/immich-server-pre-start-test.sh
	@sh tests/shelfmark-pre-start-test.sh
	@sh tests/compose-test.sh
	@sh tests/trilium-api-contract.sh
	@python3 tests/shelfmark-epub-hook-test.py
	@python3 tests/maigret-watch-test.py
	@python3 tests/openclaw-rooms-test.py
	@python3 tests/openclaw-bootstrap-test.py
	@python3 tests/kept-files-test.py
	@python3 tests/kapowarr-bootstrap-test.py
	@python3 tests/lidarr-bootstrap-test.py
	@python3 tests/navidrome-bootstrap-test.py
	@python3 tests/trackhop-bootstrap-test.py
	@python3 tests/lldap-bootstrap-test.py
	@sh tests/nextcloud-acl-bootstrap-test.sh
	@python3 tests/nextcloud-groups-bootstrap-test.py
	@python3 tests/beszel-agent-bootstrap-test.py
	@python3 tests/dockhand-oidc-bootstrap-test.py
	@python3 tests/trilium-bootstrap-test.py
	@python3 tests/yuvomi-bootstrap-test.py
	@python3 tests/paperless-bootstrap-test.py
	@python3 tests/service-not-ready-test.py
	@python3 tests/immich-server-bootstrap-test.py
	@python3 tests/gitignore-secrets-test.py
	@python3 tests/uptime-kuma-bootstrap-test.py
	@sh tests/uptime-kuma-bootstrap-test.sh
	@python3 tests/update-check-test.py
	@sh tests/routing-test.sh
	@sh tests/sarif-merge-test.sh
	@python3 tests/image-staleness-test.py
	@python3 tests/security-release-test.py
	@python3 tests/claude-automation-test.py

# Needs a running stack, which is why it is not part of `test`: it asks Traefik
# for the routing table it actually loaded, then checks each router answers a
# LAN address and refuses one outside the allowlist. CI runs the same script
# after `up --wait`.
#
# For the outside half it creates a throwaway network outside the allowlist and
# attaches Traefik and the probe container to it for the duration, then removes
# it. Nothing is restarted and no configuration is written.
smoke: ## Probe the running stack through Traefik: every router loaded, LAN admitted, outside refused, forward auth enforced
	@sh tests/routing-smoke.sh

# Not part of `test`: it pulls the OpenClaw image. CI runs it on every pull
# request that touches the image or what renders the config. image= checks a
# candidate before the bump is committed.
maigret-check: ## [image=<ref>] | Check the private scan API the assistant's maigret plugin drives, against the pinned image: session, CSRF token, scan, event stream
	@MAIGRET_CONTRACT_IMAGE="$(image)" python3 tests/maigret-api-contract.py

qbittorrent-check: ## [image=<ref>] | Run qBittorrent's two hooks against the pinned image: the rendered config loaded, the login, categories and notification set, nothing left to change on a second run
	@QBITTORRENT_CONTRACT_IMAGE="$(image)" python3 tests/qbittorrent-login-contract.py

kapowarr-check: ## [image=<ref>] | Run Kapowarr's hook against the pinned image, next to the pinned qBittorrent: root folders, settings and download client read back from its API, nothing left to change on a second run
	@KAPOWARR_CONTRACT_IMAGE="$(image)" python3 tests/kapowarr-contract.py

yubal-check: ## [image=<ref>] | Check that yubal's pinned image loads the plugin that paces its downloads: the wait before each song, the stop after three refusals, the resumption
	@YUBAL_CONTRACT_IMAGE="$(image)" python3 tests/yubal-contract.py

authelia-check: ## [image=<ref>] | Sign in to every OIDC client and open every gated host with one account per LLDAP group, against the pinned Authelia and LLDAP: each group opens what it should, and nothing else, with the right quotas, and failed logins still raise their alerts
	@AUTHELIA_CONTRACT_IMAGE="$(image)" python3 tests/authelia-contract.py

hub-check: ## [image=<ref>] | Read the hub's page from the pinned Caddy as each kind of account, in both languages: the right services, everything escaped, its list and its template never served
	@HUB_CONTRACT_IMAGE="$(image)" python3 tests/hub-contract.py

gluetun-check: ## [image=<ref>] | Check the VPN gateway's config against the pinned image, with a throwaway VPN server: traffic leaves by the tunnel, nothing leaves once it is cut, who reaches which port, the HTTP proxy and the public IP
	@GLUETUN_CONTRACT_IMAGE="$(image)" python3 tests/gluetun-contract.py

headscale-check: ## [image=<ref>] | Check who reaches what on the VPN, with the pinned Headscale and Tailscale: the services alone from an app- group, the LAN and the exit node from the household, nothing from neither
	@HEADSCALE_CONTRACT_IMAGE="$(image)" python3 tests/headscale-contract.py

speech-check: ## Build the Piper and Parakeet images and have Parakeet transcribe what Piper says, in WAV and Opus, with no way out to the internet
	@python3 tests/speech-contract.py

agentgateway-check: ## [image=<ref>] | Check the gateway's config against the pinned image, with fake providers: which key opens which surface, the assistant's tool loops and failover, MCP, and an update over an existing database
	@AGENTGATEWAY_CONTRACT_IMAGE="$(image)" python3 tests/agentgateway-contract.py

openclaw-check: ## [image=<ref>] | Check OpenClaw's rendered config against its pinned image: valid, nothing its doctor would migrate, tool loops intact, every tool denied or accepted, every module its plugins import present
	@OPENCLAW_CONTRACT_IMAGE="$(image)" python3 tests/openclaw-config-contract.py

# The same script CI runs, so a green local run means a green CI run. Gates
# whose tool is missing are reported as skipped; CI adds LINT_STRICT=1 to make
# a skip fail.
lint: ## Run every static check CI runs (shell, YAML, Python, Dockerfiles, workflows, secrets, docs)
	@sh scripts/lint.sh

preflight: check-env ## Quick env readiness check
	@sh scripts/preflight.sh

# Postgres major upgrades are dump/restore: the immich-app/postgres image ships
# one major's binaries, so pg_upgrade is not available. The old data directory
# is left untouched, so rollback is reverting compose/compose-core.yaml *and rebuilding
# backrest* — its pinned pgNN-client moved with the server, and a client newer
# than the server writes dumps that server cannot replay.
#   make pg-upgrade to=ghcr.io/immich-app/postgres:18-vectorchord1.1.1@sha256:...
# This target is one step of a procedure - docs/POSTGRES-UPGRADE.md has the rest,
# including the trap that starting the stack on the new compose file first
# silently initialises an empty cluster.
pg-upgrade: ## to=<image> | Migrate Postgres to a new major (dump/restore, old data kept)
	@if [ -z "$(to)" ]; then \
		echo "❌ Target image missing (use: make pg-upgrade to=<image>)"; exit 1; \
	fi
	@sh scripts/pg-major-upgrade.sh --to "$(to)" --apply

people: ## Apply LLDAP's groups and set up new accounts now, not the next morning
	@$(SUDO) sh scripts/lldap-people.sh

headscale-register: ## <key> | Register a headscale node
	@sh scripts/headscale-nodes.sh register "$(HEADSCALE_KEY)"

headscale-reset: ## Reset all Headscale nodes, preauth keys, and IP allocations, then enrol the Pi
	@sh scripts/headscale-nodes.sh reset

rotate-password: ## Rotate PASSWORD after a leak (LLDAP admin + Authelia only, no Postgres)
	@sh scripts/rotate-password.sh --skip-postgres

rotate-password-full: ## Same, plus every Postgres role and every other service using PASSWORD
	@sh scripts/rotate-password.sh

rotate-secret: ## TARGET=<name> | Rotate one per-service secret and propagate it (no TARGET lists them)
	@$(if $(TARGET),$(SUDO) )sh scripts/rotate-secret.sh "$(TARGET)"

check-secrets: ## Report which secrets have drifted from their consumers; changes nothing
	@sh scripts/check-secrets.sh

# No check-env dependency: this reads config/backrest/config.json, not .env, and
# it is most wanted precisely when the rest of the install is in a bad way.
recovery-kit: ## Print the five values that open the off-site backup, to store on paper
	@sh scripts/recovery-kit.sh

# Deliberately not "print every secret": .env holds the rest and Backrest
# carries it off-site, while these are generated on first start and shown in no
# UI, so a machine that is not this one has no other way to get them.
api-keys: ## Print the gateway base URLs and tokens, to paste into a client elsewhere
	@sh scripts/api-keys.sh
