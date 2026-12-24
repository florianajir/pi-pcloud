#!/bin/sh
# Downloads the GGUF weights llama-cpp serves, into the mounted /models volume.
#
# Runs INSIDE the llama.cpp image (it ships curl), started by
# scripts/llama-cpp-pre-start.sh. It lives here rather than being inlined in
# that script so the quoting stays readable and the download can be re-run by
# hand:
#   docker run --rm -v llama_models:/models \
#     -v ./config/llama-cpp/fetch-models.sh:/fetch-models.sh:ro \
#     --entrypoint sh ghcr.io/ggml-org/llama.cpp:server-bXXXXX /fetch-models.sh
#
# Idempotent: a file already checked against its pin costs no request, and a
# partial download is resumed rather than restarted.
set -eu

MODELS_DIR="${MODELS_DIR:-/models}"

# "<destination file>|<sha256>|<url>", each url at a commit of its repository
# rather than at main. docs/AI.md says how to move to a newer one.
#
# The main weights are Google's own QAT build: quantisation-aware training
# recovers most of the quality that plain post-training Q4_0 loses, at identical
# size and speed. Q4_0 specifically (not Q4_K_M) because llama.cpp repacks it
# into the ARM dotprod kernels the Pi 5's Cortex-A76 has, which is worth more
# than the quant format difference.
#
# The third file is the multi-token-prediction head, used as the draft model for
# speculative decoding. It is 57MB and roughly doubled generation speed on the
# Pi 5 in testing (5.3 -> 10.6 tok/s), because the expensive part of CPU
# inference is streaming the weights through memory once per token, and one
# pass can verify several drafted tokens. Speculative decoding does not change
# what the model outputs - drafts the main model rejects are discarded.
DOWNLOADS="
gemma-4-E2B-it-qat-Q4_0.gguf|fa401b55b07ee70a54c6dae3903c783a6e65064312529ea57175cb5f8dec6634|https://huggingface.co/google/gemma-4-E2B-it-qat-q4_0-gguf/resolve/347eef722ec7f151f37d1ef0b5c7c77d8de4efcb/gemma-4-E2B_q4_0-it.gguf
mmproj-gemma-4-E2B-it.gguf|021059cce659fe7f9170d5599761d7bbaf644b798dab9503aca30dc43e6beb14|https://huggingface.co/google/gemma-4-E2B-it-qat-q4_0-gguf/resolve/675cff42a74c774d6cb76f76d8eacb49b48c9b93/gemma-4-E2B-it-mmproj.gguf
mtp-gemma-4-E2B-it-Q4_0.gguf|718d3a44057924d5840c65a0aeedf7929366adeeda92a2006955ccabaf645ef4|https://huggingface.co/ggml-org/gemma-4-E2B-it-GGUF/resolve/64ef033dc9f85a88f88e70cceb0a7457366bea64/mtp-gemma-4-E2B-it-Q4_0.gguf
"

log() {
    echo "[fetch-models] $*" >&2
}

matches() {
    [ "$(sha256sum "$1" 2>/dev/null | cut -d' ' -f1)" = "$2" ]
}

# Hashing gigabytes at every start would cost more than the request it spares, so
# a file that passed is remembered, with its size: one cut short since fails.
remember() {
    printf '%s %s\n' "$2" "$(stat -c '%s' "$1")" >"$1.checked"
}

is_remembered() {
    [ -f "$1" ] && [ "$(cat "$1.checked" 2>/dev/null)" = "$2 $(stat -c '%s' "$1")" ]
}

fetch() {
    local dest="$MODELS_DIR/$1" sha256="$2" url="$3" failed=0
    # Named after its checksum, so that a partial of another revision is never
    # resumed into this one.
    local part="$dest.$sha256.part"

    ! is_remembered "$dest" "$sha256" || return 0

    if [ -f "$dest" ]; then
        log "Checking $1"
        if matches "$dest" "$sha256"; then
            remember "$dest" "$sha256"
            return 0
        fi
        log "$1 is not the pinned file - replacing it"
    fi

    log "Downloading $1"
    # No progress meter: this runs from systemd, where it would be thousands of
    # journald lines. The two log lines around it are the progress report.
    curl -fL --retry 3 --retry-delay 2 --no-progress-meter --continue-at - -o "$part" "$url" || failed=$?

    # Even after a failure: a partial that was whole already gets an HTTP error.
    if matches "$part" "$sha256"; then
        mv "$part" "$dest"
        remember "$dest" "$sha256"
        rm -f "$dest".*.part
        log "$1 ready"
        return 0
    fi

    # Resuming after a whole answer or an HTTP error (22) would end the same way.
    case "$failed" in 0 | 22) rm -f "$part" ;; esac

    if [ "$failed" -eq 0 ]; then
        log "ERROR: $1 does not have the checksum it is pinned to"
        return 1
    fi
    # This hook blocks the whole start, and the model already there still answers.
    if [ -f "$dest" ]; then
        log "WARNING: could not download $1 - keeping the file already there"
        return 0
    fi
    log "ERROR: $1 is missing and could not be downloaded"
    return 1
}

main() {
    mkdir -p "$MODELS_DIR"

    while IFS='|' read -r name sha256 url; do
        [ -n "$name" ] || continue
        fetch "$name" "$sha256" "$url"
    done <<EOF
$DOWNLOADS
EOF
}

main "$@"
