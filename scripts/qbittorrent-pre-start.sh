#!/bin/sh
# Pre-start: generate the WebUI password, and render qBittorrent.conf from
# template on fresh installs. Writes the config only if it does not yet exist,
# preserving runtime edits; qbittorrent-bootstrap.sh sets the login.
# A pre-start hook (scripts/stack-up.sh), so it runs before docker compose up.

set -eu

. "$(dirname "$0")/lib.sh"

QB_CONFIG_TEMPLATE="$PROJECT_DIR/config/qbittorrent/qBittorrent.conf.template"
# The `shelfmark` network (compose.yaml). Shelfmark signs in with its own
# credentials: a login bypass would give an attacker in it qBittorrent's autorun,
# inside gluetun's namespace and so on frontend.
NO_BYPASS_SUBNET="172.30.17.0/24"

# subnets_without <comma-separated CIDRs> <CIDR> : the list with <CIDR> carved
# out of whichever range holds it.
subnets_without() {
    python3 -I -c '
import ipaddress, sys
hole = ipaddress.ip_network(sys.argv[2])
nets = [ipaddress.ip_network(item.strip(), strict=False) for item in sys.argv[1].split(",")]
kept = []
for net in nets:
    holds = net.version == hole.version and hole.subnet_of(net)
    kept += sorted(net.address_exclude(hole)) if holds else [net]
print(",".join(str(net) for net in kept))
' "$1" "$2"
}

main() {
    local whitelist user config_dir config_file

    ensure_env_secrets "$QBITTORRENT_ENV_FILE" QBITTORRENT_PASSWORD ||
        die "could not generate the qBittorrent WebUI password"

    config_dir="$(resolve_data_location_path)/qbittorrent/qBittorrent"
    config_file="$config_dir/qBittorrent.conf"

    # -s, not -f: an empty file left by a failed render would be accepted forever,
    # and qBittorrent then boots with no AuthSubnetWhitelist and no username.
    if [ -s "$config_file" ]; then
        log_debug "Config already exists at $config_file, skipping"
        return 0
    fi

    user="$(get_env_value ADMIN_USER)"
    [ -n "$user" ] || die "ADMIN_USER is not set in .env"

    whitelist="$(subnets_without "$(allow_ip_ranges)" "$NO_BYPASS_SUBNET")"
    [ -n "$whitelist" ] || die "could not derive qBittorrent's AuthSubnetWhitelist"
    # qBittorrent INI format uses ", " (comma + space) as the list separator
    whitelist="$(printf '%s' "$whitelist" | sed 's/,/, /g')"

    mkdir -p "$config_dir"

    # qBittorrent writes the WebUI password hash back into this file, so it must
    # not be world-readable.
    render_template "$QB_CONFIG_TEMPLATE" \
        __ALLOW_IP_RANGES__ "$whitelist" \
        __USER__ "$user" | write_secret_file "$config_file" ||
        die "could not render $config_file"
    fix_ownership "$config_file"

    log "Rendered qBittorrent config to $config_file"
}

main "$@"
