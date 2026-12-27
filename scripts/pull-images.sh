#!/bin/sh
# Pull the images the selected profiles need. `make update`, `make update-images`
# and CI's smoke test all go through here, so a pull that passes in CI is the
# pull the Pi runs.
#
# Plain `compose pull` cancels every pull in flight at its first error: one
# connection reset on one blob throws away the other forty images, and the
# retry starts nearly from scratch. Each attempt is therefore two passes. The
# first fetches everything it can and lets failures go; the strict second one
# is left with only what is still missing, and its error names the image.
#
# An image the first pass could not refresh but that is already local at the
# tag the checkout asks for is kept, so one registry being down does not block
# an update that does not move its image. One that is not local is retried, on
# a backoff spanning about eight minutes: registries do go away that long.
#
# A download that stalls is no error, so nothing above would retry it. CI sets
# PULL_PASS_TIMEOUT, in seconds, to stop such a pass and move on to the next one,
# which keeps the images already complete. `make update` leaves it unset: on a
# slow connection a first install is long without being stuck.
#
# --ignore-buildable: update.sh rebuilds the images built here with
# `build --pull`.

set -eu

MAX_ATTEMPTS=6

name_missing_images() {
    echo "  ⚠ pull stopped after ${PULL_PASS_TIMEOUT}s; images still missing:"
    docker compose config --images | grep -v ':local$' | sort -u | while read -r image; do
        docker image inspect "$image" >/dev/null 2>&1 || echo "    $image"
    done
}

pull() {
    status=0
    ${PULL_PASS_TIMEOUT:+timeout "$PULL_PASS_TIMEOUT"} \
        docker compose pull --ignore-buildable "$@" || status=$?
    [ "$status" -ne 124 ] || name_missing_images
    return "$status"
}

pull_what_it_can() {
    pull --policy "$1" --ignore-pull-failures || [ $? -eq 124 ]
}

pull_what_is_missing() {
    pull --policy missing
}

attempt=1
delay=15
pull_what_it_can always
until pull_what_is_missing; do
    if [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then
        echo "❌ Image pull failed after $MAX_ATTEMPTS attempts"
        exit 1
    fi
    echo "  ⚠ pull attempt $attempt/$MAX_ATTEMPTS left images missing; retrying in ${delay}s..."
    sleep "$delay"
    attempt=$((attempt + 1))
    delay=$((delay * 2))
    pull_what_it_can missing
done
