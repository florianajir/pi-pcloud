#!/bin/sh
# Bootstrap Kavita's libraries: one per kind of content, because the library type
# decides how Kavita parses filenames and how it reads (right-to-left for manga, the
# comic parser for issues, the text reader for epub/pdf). Each reads its own
# read-only mount, declared on the kavita service in compose/compose-media.yaml.
#
# Also adds every library to the OIDC default set, so accounts auto-provisioned
# through Authelia can see a library added after they first logged in.
#
# Authenticates through lib.sh's kavita_token, which means this can only run once a
# Kavita admin exists; before that it warns and skips.
#
# A post-start hook (scripts/stack-up.sh). Idempotent. A refused library or setting
# does not stop the others, and fails the hook at the end.

set -eu

. "$(dirname "$0")/lib.sh"

KAVITA_CONTAINER="${KAVITA_CONTAINER:-pi-kavita}"
API="http://$KAVITA_CONTAINER:5000/api"
failed=0

# name, LibraryType, folders (container paths), FileTypeGroup ids, MetadataProvider.
# LibraryType: Manga=0, Comic=1, Book=2, Images=3, LightNovel=4, ComicVine=5.
# FileTypeGroup: Archive=1, Epub=2, Pdf=3, Images=4.
# Comics uses ComicVine because Kapowarr lays its folders out as "Series (Year)",
# which that parser reads; the provider must be one of /api/Library/metadata-providers.
# It gets a second folder for the same reason Manga does: /comics is Kapowarr's root
# folder and /comics-downloads is the qBittorrent category, for issues grabbed by hand
# when Kapowarr cannot find them. Both feed one library, so the parser and the metadata
# provider are shared and no new library id has to be added to the OIDC default set.
#
# Magazines is Comic (1) though it holds PDFs, because Kavita has no magazine type:
# issue #2578 is closed but LibraryType still ends at ComicVine. Book (2) would group
# on calibre:series, which a scanned PDF has not got, so every issue becomes its own
# series; the comic parser reads "<title> <number>" from the filename and groups them.
# Not ComicVine (5), whose parser falls back to the deepest folder name - the same
# "Volume 01" junk it already produces for Kapowarr's layout.
#
# Two things this costs, both verified on real issues:
#   - an issue must be named "<Series> <NNN>.pdf" to join its series. The folder name
#     is NOT used, so a release left as "Hackable_N59_Mars_Avril.pdf" is a series of
#     its own, and a file loose at the library root is skipped without a word.
#   - embedded metadata is switched off (enableMetadata false). A PDF's /Title beats
#     the filename, and repackaged issues carry a layout file name, a URL or
#     "Untitled" there, which split one magazine into a series per issue. It also
#     spares Kavita's own PDF parser, which rejects valid files with an indirect
#     /Length and logs a warning for each of them on every scan.
#
# Provider Hardcover (2) with matching off. /api/Library/metadata-providers takes a
# libraryType and offers only [4,2] for Comic - there is no "none" - and
# ComicBookRoundup (4) would resolve magazines against a comics review site.
DESIRED_LIBRARIES='[
  {"name":"Comics","type":5,"folders":["/comics","/comics-downloads"],"fileGroupTypes":[1,2,3,4],"metadataProvider":4},
  {"name":"Manga","type":0,"folders":["/manga","/manga-downloads"],"fileGroupTypes":[1,2,3,4],"metadataProvider":3},
  {"name":"Books","type":2,"folders":["/books"],"fileGroupTypes":[1,2,3],"metadataProvider":3},
  {"name":"Magazines","type":1,"folders":["/magazines"],"fileGroupTypes":[1,2,3,4],"metadataProvider":2,"allowMetadataMatching":false,"enableMetadata":false}
]'

kv_get() {
    docker_curl_raw -sS -H "Authorization: Bearer $TOKEN" "$API/$1"
}

# kv_post <path>; JSON body on stdin. Echoes the HTTP status code.
kv_post() {
    docker_curl_send_json POST -H "Authorization: Bearer $TOKEN" "$API/$1"
}

# The create and update endpoints take the same DTO; only "id" differs, and update
# refuses an id that does not exist. Everything not in $desired keeps Kavita's
# defaults on create, and its current value on update.
#
# $3 carries the exclude patterns to keep on update. They are set by hand in
# Kavita, for instance to hide a seeded original whose repaired copy sits beside
# it, and an update for drift elsewhere must not reset them.
library_payload() {
    printf '%s' "$1" | jq -c --argjson id "$2" --argjson excludes "${3:-[\"\"]}" '
        {
          id: $id,
          name, type, folders, fileGroupTypes, metadataProvider,
          folderWatching: true,
          includeInDashboard: true,
          includeInSearch: true,
          manageCollections: false,
          manageReadingLists: false,
          allowScrobbling: false,
          # Per-library, defaulting to on so the three original libraries keep the
          # value they were created with. Spelt out rather than `// true`, which
          # would read an explicit false as absent and flip it back on.
          allowMetadataMatching: (if has("allowMetadataMatching") then .allowMetadataMatching else true end),
          enableMetadata: (if has("enableMetadata") then .enableMetadata else true end),
          removePrefixForSortName: false,
          inheritWebLinksFromFirstChapter: false,
          defaultLanguage: "",
          excludePatterns: $excludes
        }'
}

# Fails when the answer is not a list. The emptiness check is for jq 1.6, whose -e
# passes on no input at all.
list_libraries() {
    local answer=""
    answer="$(kv_get Library/libraries 2>/dev/null)" || return 1
    [ -n "$answer" ] || return 1
    printf '%s' "$answer" | jq -ce 'if type == "array" then . else empty end' 2>/dev/null
}

ensure_libraries() {
    local existing="" desired="" name="" current="" id="" code="" drift="" excludes=""
    existing="$(list_libraries)" || {
        log_error "could not list Kavita's libraries; none was created or updated"
        failed=1
        return 0
    }

    # One desired library per line, compact, so the loop can stay POSIX. Not piped
    # into it: `failed` would be set in a subshell.
    while IFS= read -r desired; do
        name="$(printf '%s' "$desired" | jq -r '.name')"
        current="$(printf '%s' "$existing" | jq -c --arg n "$name" '.[] | select(.name == $n)')"

        if [ -z "$current" ]; then
            code="$(library_payload "$desired" 0 | kv_post "Library/create")"
            case "$code" in
                20*) log "Created Kavita library '$name'" ;;
                *)   log_error "creating Kavita library '$name' returned HTTP $code"; failed=1 ;;
            esac
            continue
        fi

        # Only the fields this script owns are compared; the folder list is compared
        # as a set so Kavita reordering it is not read as drift.
        id="$(printf '%s' "$current" | jq -r '.id')"
        drift="$(printf '%s' "$current" | jq --argjson d "$desired" '
            (.type != $d.type)
            or ((.folders | sort) != ($d.folders | sort))
            or ((.libraryFileTypes | sort) != ($d.fileGroupTypes | sort))
            or (.allowMetadataMatching != (if ($d | has("allowMetadataMatching")) then $d.allowMetadataMatching else true end))
            or (.enableMetadata != (if ($d | has("enableMetadata")) then $d.enableMetadata else true end))')"

        if [ "$drift" != "true" ]; then
            log_debug "Kavita library '$name' already correct"
            continue
        fi

        excludes="$(printf '%s' "$current" | jq -c '.excludePatterns // [""]')"
        code="$(library_payload "$desired" "$id" "$excludes" | kv_post "Library/update")"
        case "$code" in
            20*) log "Updated Kavita library '$name' (type/folders/file types/metadata)" ;;
            *)   log_error "updating Kavita library '$name' returned HTTP $code"; failed=1 ;;
        esac
    done <<EOF
$(printf '%s' "$DESIRED_LIBRARIES" | jq -c '.[]')
EOF
}

# Auto-provisioned OIDC accounts only get the libraries listed here, and the list is
# frozen at the value it had when each library was created - so a library added later
# is invisible to them until it is added.
ensure_oidc_default_libraries() {
    local settings="" ids="" updated="" code=""
    settings="$(kv_get Settings 2>/dev/null)" || settings=""
    ids="$(list_libraries)" || ids=""
    if [ -z "$settings" ] || [ -z "$ids" ] ||
        ! printf '%s' "$settings" | jq -e '.oidcConfig' >/dev/null 2>&1; then
        log_error "could not read Kavita's settings and libraries; the default libraries of new accounts are unchanged"
        failed=1
        return 0
    fi
    ids="$(printf '%s' "$ids" | jq -c '[.[].id] | sort')"

    if [ "$(printf '%s' "$settings" | jq -c --argjson i "$ids" '(.oidcConfig.defaultLibraries | sort) == $i')" = "true" ]; then
        log_debug "OIDC default libraries already cover every library"
        return 0
    fi

    updated="$(printf '%s' "$settings" | jq -c --argjson i "$ids" '.oidcConfig.defaultLibraries = $i')"
    code="$(printf '%s' "$updated" | kv_post "Settings")"
    case "$code" in
        20*) log "OIDC default libraries set to $ids" ;;
        *)   log_error "setting the default libraries of new accounts returned HTTP $code"; failed=1 ;;
    esac
}

main() {
    container_is_running "$KAVITA_CONTAINER" || { log "Kavita not running, skipping"; return 0; }
    wait_for_http_endpoint "$API/health" "Kavita HTTP API" 60 5 >/dev/null 2>&1 || true

    TOKEN="$(kavita_token "$KAVITA_CONTAINER")" ||
        die "Kavita gave no token for its admin's API key; its libraries are not configured"
    if [ -z "$TOKEN" ]; then
        # Expected on a fresh install: no admin has registered yet, so no API key.
        log_warn "no Kavita admin API key yet; skipping library bootstrap"
        return 0
    fi

    ensure_libraries
    ensure_oidc_default_libraries
    [ "$failed" -eq 0 ] || return 1
    log_debug "Kavita library bootstrap complete"
}

main "$@"
