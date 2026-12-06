#!/usr/bin/env bash
# Install one release and make it current. Runs as the deploy user (mail-semantic-deploy).
#
#   release.sh TARBALL VERSION
#
# TARBALL is a `git archive` of the repository. The release goes to
# /opt/mail-semantic-search/releases/VERSION with its own venv; then the `current`
# link moves to it, migrations run, and the API restarts. If migrations or the
# restart fail, `current` goes back to the previous release. Migrations are not
# rolled back, so each migration must keep working with the code before it.
#
# CI runs it from the tarball it uploads:
#   tar -xzf TARBALL -O deploy/release.sh | bash -s -- TARBALL VERSION
set -euo pipefail

BASE=${MSS_BASE:-/opt/mail-semantic-search}
ETC=${MSS_ETC:-/etc/mail-semantic-search}
KEEP_RELEASES=${KEEP_RELEASES:-5}
API_HEALTH_URL=${API_HEALTH_URL:-http://127.0.0.1:8095/health}
HEALTH_DEADLINE_S=${HEALTH_DEADLINE_S:-60}
EMBED_UNIT=/etc/systemd/system/mail-semantic-embed.service

log() { printf '%s release: %s\n' "$(date -u +%FT%TZ)" "$*" >&2; }
die() { log "error: $*"; exit 1; }

[ $# -eq 2 ] || die "usage: release.sh TARBALL VERSION"
tarball=$(readlink -f "$1")
version=$2
[[ $version =~ ^[A-Za-z0-9._+-]+$ ]] || die "invalid version: $version"
[ -f "$tarball" ] || die "no such tarball: $tarball"

cd "$BASE"
# Files must be readable by the service user and the web server, whatever the caller's umask.
umask 022
# One release at a time on this host (a CI deploy and an install.sh bootstrap, say): they
# share the embedding venvs and the `current` link.
exec 9>"$BASE/.release.lock"
flock -w 900 9 || die "another release is still running ($BASE/.release.lock)"

releases=$BASE/releases
dest=$releases/$version
previous=
[ -L "$BASE/current" ] && previous=$(readlink -f "$BASE/current")
[ "$previous" != "$dest" ] || die "$version is already the current release"

# -- build the release in place (venvs cannot be moved), then switch to it ------------------
rm -rf "$dest"
mkdir -p "$dest"
trap 'rm -rf "$dest"' EXIT
log "unpacking $version"
tar -xzf "$tarball" -C "$dest"

log "creating venv"
python3 -m venv "$dest/venv"
"$dest/venv/bin/pip" install --quiet --no-cache-dir --disable-pip-version-check \
    -r "$dest/requirements.txt"

# The embedding service, when installed, gets a venv built from this release's
# requirements. Venvs are shared between releases with the same requirements (PyTorch
# is large) and linked from each release, so a rollback brings back the matching one.
if [ -f "$EMBED_UNIT" ]; then
    req_hash=$(sha256sum "$dest/embedding/requirements.txt" | cut -c1-16)
    embed_venv=$BASE/embedding-venvs/$req_hash
    if [ ! -f "$embed_venv/.complete" ]; then
        log "creating embedding venv $req_hash (downloads PyTorch, CPU build)"
        rm -rf "$embed_venv"
        mkdir -p "$BASE/embedding-venvs"
        python3 -m venv "$embed_venv"
        "$embed_venv/bin/pip" install --quiet --no-cache-dir --disable-pip-version-check \
            --extra-index-url https://download.pytorch.org/whl/cpu \
            -r "$dest/embedding/requirements.txt"
        chmod -R a+rX "$embed_venv"
        touch "$embed_venv/.complete"
    fi
    # The service user must reach it (e.g. a venv from before umask was set here).
    chmod a+rx "$BASE/embedding-venvs" "$embed_venv"
    ln -sfn "../../embedding-venvs/$req_hash" "$dest/embedding-venv"
fi

# Server-specific plugin settings live outside the release.
if [ -f "$ETC/roundcube-plugin.inc.php" ]; then
    cp "$ETC/roundcube-plugin.inc.php" "$dest/roundcube/semantic_search/config.inc.php"
fi

# Readable by the web server (Roundcube loads the plugin from here).
chmod -R a+rX "$dest"
trap - EXIT

# -- switch ---------------------------------------------------------------------------------
point_current_at() {
    ln -sfn "$1" "$BASE/current.new"
    mv -Tf "$BASE/current.new" "$BASE/current"
}

rollback() {
    log "rolling back: $*"
    if [ -n "$previous" ]; then
        point_current_at "$previous"
        sudo -n systemctl restart mail-semantic-api.service || true
        log "current is $(basename "$previous") again"
    else
        rm -f "$BASE/current"
        log "no previous release; removed the current link"
    fi
    exit 1
}

point_current_at "releases/$version"
log "current is $version"

log "running migrations"
sudo -n systemctl start mail-semantic-migrate.service ||
    rollback "migrations failed (journalctl -u mail-semantic-migrate.service)"

log "restarting API"
sudo -n systemctl restart mail-semantic-api.service || rollback "API restart failed"

# The API answers /health once it has loaded. A 5xx means it runs but a dependency
# (database, embedding service) is down, which a code rollback would not fix.
status=000
deadline=$((SECONDS + HEALTH_DEADLINE_S))
while [ "$SECONDS" -lt "$deadline" ]; do
    status=$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 2 --max-time 10 \
        "$API_HEALTH_URL" || true)
    [ "$status" != 000 ] && break
    sleep 1
done
[ "$status" != 000 ] || rollback "API did not start listening"
[ "$status" = 200 ] || log "warning: $API_HEALTH_URL returned HTTP $status"

# The optional embedding service runs code and a venv from the release too. Restart it
# when either changed, or when it is not running (e.g. a previous start failed).
if [ -f "$EMBED_UNIT" ]; then
    if ! systemctl is-active --quiet mail-semantic-embed.service 2>/dev/null ||
        ! diff -rq "$dest/embedding" "${previous:-/nonexistent}/embedding" >/dev/null 2>&1 ||
        [ "$(readlink "$dest/embedding-venv")" != "$(readlink "${previous:-/nonexistent}/embedding-venv" 2>/dev/null)" ]; then
        log "restarting embedding service"
        sudo -n systemctl restart mail-semantic-embed.service ||
            log "warning: embedding service restart failed (journalctl -u mail-semantic-embed.service)"
    fi
fi

# -- prune ----------------------------------------------------------------------------------
current_real=$(readlink -f "$BASE/current")
mapfile -t old < <(
    find "$releases" -mindepth 1 -maxdepth 1 -type d ! -name '.*' -printf '%T@ %p\n' |
        sort -rn | cut -d' ' -f2- | tail -n +"$((KEEP_RELEASES + 1))"
)
for dir in "${old[@]}"; do
    [ "$dir" = "$current_real" ] || [ "$dir" = "$previous" ] || rm -rf "$dir"
done
# Embedding venvs that no remaining release links to.
if [ -d "$BASE/embedding-venvs" ]; then
    shopt -s nullglob
    for venv in "$BASE"/embedding-venvs/*/; do
        name=$(basename "$venv")
        # No pipe into `grep -q`: with pipefail, an early exit would read as "unused".
        users=$(find "$releases" -mindepth 2 -maxdepth 2 -name embedding-venv -lname "*/$name")
        [ -n "$users" ] || rm -rf "$venv"
    done
fi
# The tarball may sit in a folder the deploy user cannot write to (install.sh).
rm -f "$tarball" 2>/dev/null || true

log "released $version"
