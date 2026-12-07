#!/bin/sh
# The image seeds config/ only when the directory is empty, and the
# custom.config.php bind mount makes it non-empty before the entrypoint looks:
# a fresh install would get no redis.config.php (every occ run fails with
# NOAUTH), no apps.config.php and no smtp.config.php. Copy what it would have.
set -eu

for seed in /usr/src/nextcloud/config/*; do
    target="/var/www/html/config/${seed##*/}"
    [ -e "$target" ] || cp -p "$seed" "$target"
done
