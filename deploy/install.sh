#!/usr/bin/env bash
# One-time server setup for mail-semantic-search. Run as root from a checkout:
#
#   sudo deploy/install.sh [options]
#
# Options:
#   --deploy-key KEY            Public SSH key CI deploys with (added for mail-semantic-deploy)
#   --roundcube-plugins-dir DIR Roundcube's plugins folder; links semantic_search into it
#   --web-group GROUP           Group the web server (PHP) runs as; may read the API token
#   --with-embedding            Also install the bundled embedding service (port 8096)
#   --no-release                Do not deploy this checkout as the first release
#
# Safe to run again: it creates what is missing and leaves existing secrets, config,
# database and data alone. Re-run it after changing deploy/systemd or this script.
#
# The database in DATABASE_URL must be on a PostgreSQL cluster on this server (local
# host or socket, any port): the script creates the role, database and extension there
# as the postgres superuser. Remote databases are not supported.
#
# Root never writes into, changes the owner of, or runs anything from paths the deploy
# user controls (/opt/mail-semantic-search and its home directory); those steps run as
# the deploy user.
#
# Requires: PostgreSQL with pgvector, python3 (3.11+) with venv, curl, sudo.
set -euo pipefail

BASE=/opt/mail-semantic-search
ETC=/etc/mail-semantic-search
SERVICE_USER=mail-semantic
DEPLOY_USER=mail-semantic-deploy
DB_NAME=mail_semantic
DB_ROLE=mail_semantic
REPO=$(cd "$(dirname "$0")/.." && pwd)

deploy_key=
plugins_dir=
web_group=
with_embedding=0
first_release=1

while [ $# -gt 0 ]; do
    case $1 in
        --deploy-key) deploy_key=$2; shift 2 ;;
        --roundcube-plugins-dir) plugins_dir=${2%/}; shift 2 ;;
        --web-group) web_group=$2; shift 2 ;;
        --with-embedding) with_embedding=1; shift ;;
        --no-release) first_release=0; shift ;;
        -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
done

log() { printf '== %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root"
command -v psql >/dev/null || die "PostgreSQL client (psql) not found"
command -v curl >/dev/null || die "curl not found"
python3 -c 'import sys, venv; sys.exit(sys.version_info < (3, 11))' ||
    die "python3 3.11+ with the venv module is required (apt install python3-venv)"
[ -z "$web_group" ] || getent group "$web_group" >/dev/null || die "no such group: $web_group"
[ -z "$plugins_dir" ] || [ -d "$plugins_dir" ] || die "no such directory: $plugins_dir"

# Connects to the cluster on DATABASE_URL's port once that is known (see below).
db_port=
psql_admin() { sudo -u postgres psql ${db_port:+-p "$db_port"} -v ON_ERROR_STOP=1 -qAt "$@"; }
as_deploy() { sudo -u "$DEPLOY_USER" -H "$@"; }
psql_admin -c 'SELECT 1' >/dev/null || die "cannot connect to PostgreSQL as postgres"
[ "$(psql_admin -c "SELECT count(*) FROM pg_available_extensions WHERE name = 'vector'")" = 1 ] ||
    die "pgvector is not installed (e.g. apt install postgresql-18-pgvector)"

# -- users ----------------------------------------------------------------------------------
log "users"
id "$SERVICE_USER" >/dev/null 2>&1 ||
    useradd --system --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
id "$DEPLOY_USER" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$DEPLOY_USER"

if [ -n "$deploy_key" ]; then
    # As the deploy user: root must not follow links in a home directory it does not own.
    # `restrict` turns off forwarding, agent and PTY for this key.
    # shellcheck disable=SC2016 # expanded by the deploy user's shell
    printf 'restrict %s\n' "$deploy_key" | as_deploy sh -c '
        umask 077
        mkdir -p "$HOME/.ssh"
        line=$(cat)
        touch "$HOME/.ssh/authorized_keys"
        grep -qxF "$line" "$HOME/.ssh/authorized_keys" ||
            printf "%s\n" "$line" >>"$HOME/.ssh/authorized_keys"'
fi

# -- directories ----------------------------------------------------------------------------
log "directories"
# The deploy user owns the base folder so it can switch the `current` link. Its parent
# is root's, so the folder itself cannot be swapped; everything inside it is created by
# the deploy user.
install -d -m 755 -o "$DEPLOY_USER" -g "$DEPLOY_USER" "$BASE"
as_deploy sh -c "umask 022; mkdir -p '$BASE/releases'; mkdir -p -m 700 '$BASE/incoming'"
install -d -m 755 -o root -g root "$ETC"

# -- configuration and secrets --------------------------------------------------------------
log "configuration"
secret() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }

if [ ! -f "$ETC/env" ]; then
    embed_url=http://127.0.0.1:8096
    umask 077
    cat >"$ETC/env" <<EOF
DATABASE_URL=postgresql://$DB_ROLE:$(secret)@127.0.0.1:5432/$DB_NAME
EMBED_URL=$embed_url
API_TOKEN=$(secret)
EOF
    umask 022
    log "wrote $ETC/env with new secrets; set EMBED_URL there if you use another embedding service"
fi
chown "root:$SERVICE_USER" "$ETC/env"
chmod 640 "$ETC/env"

env_value() { sed -n "s/^$1=//p" "$ETC/env" | tail -1; }
database_url=$(env_value DATABASE_URL)
api_token=$(env_value API_TOKEN)
[ -n "$database_url" ] && [ -n "$api_token" ] || die "$ETC/env lacks DATABASE_URL or API_TOKEN"

if [ ! -f "$ETC/api.token" ]; then
    (umask 077; printf '%s\n' "$api_token" >"$ETC/api.token")
fi
if [ -n "$web_group" ]; then
    chown "root:$web_group" "$ETC/api.token"
    chmod 640 "$ETC/api.token"
fi
[ "$(tr -d '\n' <"$ETC/api.token")" = "$api_token" ] ||
    log "warning: $ETC/api.token differs from API_TOKEN in $ETC/env"

if [ ! -f "$ETC/mailboxes.json" ]; then
    install -m 644 "$REPO/deploy/config/mailboxes.example.json" "$ETC/mailboxes.json"
    log "wrote $ETC/mailboxes.json from the example: list your mailboxes there"
fi

if [ -n "$plugins_dir" ] && [ ! -f "$ETC/roundcube-plugin.inc.php" ]; then
    # Keep the settings of a plugin that is already installed; else start from the defaults.
    existing=$plugins_dir/semantic_search/config.inc.php
    if [ -f "$existing" ] && [ ! -L "$plugins_dir/semantic_search" ]; then
        install -m 644 "$existing" "$ETC/roundcube-plugin.inc.php"
        log "kept the settings of the installed plugin in $ETC/roundcube-plugin.inc.php"
    else
        install -m 644 "$REPO/roundcube/semantic_search/config.inc.php.dist" \
            "$ETC/roundcube-plugin.inc.php"
    fi
fi

# -- database -------------------------------------------------------------------------------
log "database"
read -r db_user db_password db_name db_host url_port < <(python3 - "$database_url" <<'EOF'
import sys
from urllib.parse import parse_qs, unquote, urlsplit
u = urlsplit(sys.argv[1])
q = parse_qs(u.query)
host = u.hostname or q.get("host", ["-"])[0] or "-"
port = u.port or q.get("port", [5432])[0]
print(unquote(u.username or ""), unquote(u.password or ""), u.path.lstrip("/"), host, port)
EOF
)
[ "$db_user" = "$DB_ROLE" ] && [ "$db_name" = "$DB_NAME" ] ||
    log "note: DATABASE_URL uses role $db_user and database $db_name"
case $db_host in
    -|localhost|127.0.0.1|::1|/*) ;;
    *) die "DATABASE_URL points to $db_host: the database must be on this server (remote databases are not supported)" ;;
esac
db_port=$url_port
psql_admin -c 'SELECT 1' >/dev/null ||
    die "no local PostgreSQL cluster on port $db_port (from DATABASE_URL)"

if [ "$(psql_admin -c "SELECT count(*) FROM pg_roles WHERE rolname = '$db_user'")" = 0 ]; then
    # psql substitutes :variables only in commands read from stdin, not in -c.
    psql_admin -v role="$db_user" -v password="$db_password" <<<"CREATE ROLE :\"role\" LOGIN PASSWORD :'password'"
fi
if [ "$(psql_admin -c "SELECT count(*) FROM pg_database WHERE datname = '$db_name'")" = 0 ]; then
    psql_admin -v db="$db_name" -v role="$db_user" <<<'CREATE DATABASE :"db" OWNER :"role"'
fi
# Only a superuser may create the extension; the migrations then find it in place.
psql_admin -d "$db_name" -c 'CREATE EXTENSION IF NOT EXISTS vector'

# -- systemd units and sudo rules -----------------------------------------------------------
log "systemd units"
units=(mail-semantic-api.service mail-semantic-sync.service mail-semantic-sync.timer
    mail-semantic-migrate.service)
[ "$with_embedding" = 0 ] || units+=(mail-semantic-embed.service)
for unit in "${units[@]}"; do
    install -m 644 "$REPO/deploy/systemd/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload

log "sudo rules for $DEPLOY_USER"
sudoers=$(mktemp)
cat >"$sudoers" <<EOF
# Installed by mail-semantic-search deploy/install.sh. The deploy user may only
# run migrations (as $SERVICE_USER, through the unit) and restart the services.
$DEPLOY_USER ALL=(root) NOPASSWD: /usr/bin/systemctl start mail-semantic-migrate.service, \\
    /usr/bin/systemctl restart mail-semantic-api.service, \\
    /usr/bin/systemctl restart mail-semantic-embed.service
EOF
visudo -cqf "$sudoers" || die "generated sudoers file is invalid"
install -m 440 "$sudoers" /etc/sudoers.d/mail-semantic-deploy
rm -f "$sudoers"

# -- release --------------------------------------------------------------------------------
# A release builds its own venvs, including the embedding service's when that unit is
# installed. Deploy this checkout when there is no release yet, or when the embedding
# service was just added and the current release has no venv for it.
need_release=0
[ -e "$BASE/current" ] || need_release=1
[ "$with_embedding" = 0 ] || [ -e "$BASE/current/embedding-venv" ] || need_release=1
if [ "$first_release" = 1 ] && [ "$need_release" = 1 ]; then
    version=bootstrap-$(git -c safe.directory="$REPO" -C "$REPO" describe --tags --always 2>/dev/null || echo local)-$(date -u +%Y%m%d%H%M%S)
    log "release $version from this checkout"
    # Built in a folder only root can write to; the deploy user may read it.
    stage=$(mktemp -d)
    trap 'rm -rf "$stage"' EXIT
    chmod 755 "$stage"
    git -c safe.directory="$REPO" -C "$REPO" archive --format=tar.gz -o "$stage/release.tar.gz" HEAD
    chmod 644 "$stage/release.tar.gz"
    # The same way CI deploys: the deploy user runs release.sh from the tarball.
    tar -xzf "$stage/release.tar.gz" -O deploy/release.sh |
        (cd "$BASE" && as_deploy bash -s -- "$stage/release.tar.gz" "$version")
fi

# -- Roundcube plugin -----------------------------------------------------------------------
if [ -n "$plugins_dir" ]; then
    link=$plugins_dir/semantic_search
    target=$BASE/current/roundcube/semantic_search
    if [ -d "$link" ] && [ ! -L "$link" ]; then
        backup=/var/backups/mail-semantic-search/semantic_search.$(date -u +%Y%m%d%H%M%S)
        install -d -m 700 /var/backups/mail-semantic-search
        mv "$link" "$backup"
        log "moved the existing plugin folder to $backup"
    fi
    ln -sfn "$target" "$link"
    # Web servers that follow symlinks only when owners match (Apache's SymLinksIfOwnerMatch,
    # which Plesk sets for Roundcube) refuse a root-owned link to the deploy user's release,
    # and the browser then gets 403 for the plugin's JS and CSS. Give the link the target's owner.
    chown -h "$DEPLOY_USER:$DEPLOY_USER" "$link"
    log "linked $link -> $target (add 'semantic_search' to Roundcube's \$config['plugins'])"
fi

# -- enable ---------------------------------------------------------------------------------
log "enabling services"
systemctl enable --quiet mail-semantic-api.service mail-semantic-sync.timer
if [ "$with_embedding" = 1 ]; then
    systemctl enable --quiet mail-semantic-embed.service
    if [ -x "$BASE/current/embedding-venv/bin/uvicorn" ]; then
        # Restart, not just start: a re-run may have changed the unit (e.g. the model revision).
        systemctl restart mail-semantic-embed.service
    else
        log "the current release has no embedding venv yet; the next release builds it and starts" \
            "mail-semantic-embed.service (or run this again without --no-release)"
    fi
fi
if [ -e "$BASE/current" ]; then
    systemctl restart mail-semantic-api.service
    systemctl start mail-semantic-sync.timer
fi

log "done"
