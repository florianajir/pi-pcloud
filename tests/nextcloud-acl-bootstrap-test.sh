#!/bin/sh
# Tests for scripts/nextcloud-acl-bootstrap.sh: what it grants, on real ACLs in a
# temporary tree, and that it fails when it could not. Run with `make test`.
set -eu

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
export WORK
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=tests/testlib.sh
. "$(dirname "$0")/testlib.sh"

mkdir -p "$WORK/scripts" "$WORK/bin" "$WORK/media/download/books" "$WORK/media/paperless/consume"
cp "$REPO_DIR/scripts/nextcloud-acl-bootstrap.sh" "$REPO_DIR/scripts/lib.sh" "$WORK/scripts/"
printf 'DATA_LOCATION=%s\n' "$WORK/media" >"$WORK/.env"
: >"$WORK/media/download/books/before.epub"
chmod -R u=rwX,go=rX "$WORK/media"

printf '#!/bin/sh\nexec "$@"\n' >"$WORK/bin/sudo"
chmod +x "$WORK/bin/sudo"
PATH="$WORK/bin:$PATH"
export PATH

run() {
    out="$(sh "$WORK/scripts/nextcloud-acl-bootstrap.sh" 2>&1)" && rc=0 || rc=$?
}

# What uid <uid> may do with <path>, the mask applied.
rights() {
    getfacl -cnpe "$WORK/media/$2" | sed -n "s/^user:$1:\([rwx-]*\)[[:space:]]*#effective:\([rwx-]*\)\$/\2/p; s/^user:$1:\([rwx-]*\)\$/\1/p"
}

run
ok       "the libraries are granted"                    "$rc" 0
ok       "  Nextcloud can write into a folder"          "$(rights 33 download/books)" rwx
ok       "  and to a file, without making it a program" "$(rights 33 download/books/before.epub)" rw-
ok       "  so can the services"                        "$(rights 1000 paperless/consume)" rwx
check    "  a library nothing created is left out"      test ! -e "$WORK/media/comics"

(umask 022 && mkdir "$WORK/media/download/books/after" && : >"$WORK/media/download/books/after/new.epub")
ok       "a later folder inherits it, umask or not"     "$(rights 33 download/books/after)" rwx
ok       "  and so does what is put in it"              "$(rights 33 download/books/after/new.epub)" rw-

# FAILS: how many calls on the downloads are refused before one is let through.
real_setfacl="$(command -v setfacl)"
cat >"$WORK/bin/setfacl" <<STUB
#!/bin/sh
printf '%s\n' "\$*" >>"$WORK/calls"
case "\$*" in
    *"$WORK/media/download") [ "\$(grep -c 'media/download\$' "$WORK/calls")" -gt "\$FAILS" ] || exit 1 ;;
esac
exec "$real_setfacl" "\$@"
STUB
chmod +x "$WORK/bin/setfacl"

FAILS=1
export FAILS
run
ok       "a file that moved away during the walk is not a failure" "$rc" 0

rm "$WORK/calls"
FAILS=2
run
ok       "a library that refuses the ACL fails the hook" "$rc" 1
contains "  which names it"                              "$out" "$WORK/media/download"
contains "  and still does the others"                   "$(cat "$WORK/calls")" "$WORK/media/paperless/consume"

finish
