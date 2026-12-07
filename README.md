# mail-semantic-search

Search your mail by meaning from Roundcube, without storing any mail text.

A sync job reads Dovecot Maildirs, turns each message (and its PDF and text attachments) into
768-dimension vectors in RAM, and stores only the vectors with pointers back to the message:
a content hash, folder, UID, UIDVALIDITY, date and an attachment flag. No subject, body,
sender, recipient, file name or attachment text is ever written to the database. A small API
answers searches with `(folder, uid)` pairs, and Roundcube fetches the messages from Dovecot
as usual.

```
Maildir ──read-only──► sync (every 5 min) ──► PostgreSQL + pgvector
                         │                          ▲
                         ▼                          │
                  embedding service ◄──── API 127.0.0.1:8095 ◄──── Roundcube plugin
                  (LaBSE, 768-dim)                                 (`~query` or toggle)
```

| Part | Where | Runs as |
| --- | --- | --- |
| `api.py` | FastAPI on 127.0.0.1:8095 | `mail-semantic` |
| `sync.py` | `mail-semantic-sync.timer`, every 5 minutes | `mail-semantic` + read-only `CAP_DAC_READ_SEARCH` |
| `migrations/` | Alembic, run on every deploy | `mail-semantic` |
| `roundcube/semantic_search/` | Roundcube plugin, linked into Roundcube's `plugins/` | web server |
| `embedding/` | Optional LaBSE embedding service on 127.0.0.1:8096 | `mail-semantic` |

## Requirements

- Linux with systemd, Dovecot with Maildir storage
- PostgreSQL 16+ with [pgvector](https://github.com/pgvector/pgvector) 0.8+
  (on Debian/Ubuntu with the PGDG repository: `apt install postgresql-18-pgvector`)
- Python 3.11+ with `venv` (`apt install python3-venv`), `curl`, `git`, `sudo`
- Roundcube 1.6
- An embedding service with the API described in [`embedding/main.py`](embedding/main.py).
  The bundled one needs about 2 GB of RAM and downloads a 1.8 GB model once.

## Deploy your own

### 1. Fork and set up the server

Fork the repository, then on the server, as root:

```bash
git clone https://github.com/<you>/mail-semantic-search.git
cd mail-semantic-search
ssh-keygen -t ed25519 -N "" -f ./ci_deploy_key -C "mail-semantic-search CI"

deploy/install.sh \
  --deploy-key "$(cat ./ci_deploy_key.pub)" \
  --roundcube-plugins-dir /var/lib/roundcube/plugins \
  --web-group www-data \
  --with-embedding
```

- `--roundcube-plugins-dir`: Roundcube's `plugins` folder (Plesk:
  `/usr/share/psa-roundcube/plugins`).
- `--web-group`: the group PHP runs as for Roundcube (Plesk: `roundcube_sysgroup`). It may read
  the API token.
- `--with-embedding`: install the bundled embedding service. Leave it out if you already run one,
  and set `EMBED_URL` in `/etc/mail-semantic-search/env`.

`install.sh` creates the `mail-semantic` service user and the `mail-semantic-deploy` user CI logs
in as. It creates the database and role with a generated password, installs the systemd units and
a sudo rule that lets the deploy user only run migrations and restart the services, deploys the
checkout as the first release, and links the plugin into Roundcube. You can run it again at any
time: it keeps existing secrets, configuration and data. The database in `DATABASE_URL` must be on
a PostgreSQL cluster on the same server; remote databases are not supported. Re-run it after changing
`deploy/systemd/` or `deploy/install.sh`; releases do not update those.

### 2. Configure

- `/etc/mail-semantic-search/mailboxes.json`: the mailboxes to index and their Maildirs
  (see [`deploy/config/mailboxes.example.json`](deploy/config/mailboxes.example.json)). The
  `mailbox` value must be the IMAP login name Roundcube uses.
- `/etc/mail-semantic-search/env`: database URL, embedding service URL, API token
  ([`deploy/config/env.example`](deploy/config/env.example)).
- `/etc/mail-semantic-search/roundcube-plugin.inc.php`: plugin settings (limit, minimum score,
  timeout). Copied into each release.
- Add `semantic_search` to `$config['plugins']` in Roundcube's `config.inc.php`.

The first sync of a large mailbox takes a while; follow it with
`journalctl -fu mail-semantic-sync.service`.

### 3. Set up CI deploys

In the fork's GitHub settings (Settings → Secrets and variables → Actions):

| Kind | Name | Value |
| --- | --- | --- |
| Variable | `DEPLOY_HOST` | the server's host name |
| Variable | `DEPLOY_USER` | optional; default `mail-semantic-deploy` |
| Secret | `DEPLOY_SSH_KEY` | contents of `ci_deploy_key` (the private key) |
| Secret | `DEPLOY_KNOWN_HOSTS` | output of `ssh-keyscan <host>` |

Then delete `ci_deploy_key` from the server. Create a `production` environment if you want
deploys to wait for approval.

Push a version tag to deploy:

```bash
git tag v1.0.0 && git push origin v1.0.0
```

The deploy workflow runs CI, uploads `git archive` of the tag, and runs
[`deploy/release.sh`](deploy/release.sh) on the server. It installs the release into
`/opt/mail-semantic-search/releases/v1.0.0` with its own venv (and, with the bundled embedding
service, a link to an embedding venv built from that release's `embedding/requirements.txt`,
shared by releases with the same requirements), points
`/opt/mail-semantic-search/current` at it, runs migrations and restarts the API. If migrations
or the restart fail, `current` goes back to the previous release, with its venvs. The last five
releases are kept.

To roll back, run the Deploy workflow by hand with an earlier tag. Migrations are never rolled
back automatically, so each migration must keep working with the code of the release before it.

### Plesk

- Maildirs are under `/var/qmail/mailnames/<domain>/<user>/Maildir`.
- Roundcube is in `/usr/share/psa-roundcube`; its plugin list is in
  `/usr/share/psa-roundcube/config/config.inc.php`.
- Plesk's Apache configuration for Roundcube uses `Options +SymLinksIfOwnerMatch`, so the plugin
  link must belong to the same user as its target. `install.sh` sets the owner to
  `mail-semantic-deploy`. If the plugin's JavaScript and CSS return 403 (the semantic search toggle
  is missing from the search options menu, though `~` searches still work), check
  `ls -l /usr/share/psa-roundcube/plugins/semantic_search` and re-run `deploy/install.sh`.
- A Plesk update of Roundcube can replace the `plugins` folder. If the plugin disappears after
  an update, re-run `deploy/install.sh` to restore the link.

## Database migrations

The schema lives in [`migrations/versions/`](migrations/versions). To change it:

```bash
.venv/bin/alembic revision -m "add something"   # then write upgrade() and downgrade()
```

Write the SQL by hand with `op.execute` or Alembic operations; there are no ORM models. The
baseline revision `0001` uses `IF NOT EXISTS`, so it also adopts a database that was created
before migrations existed.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt

docker run -d --name mss-pg -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 \
  pgvector/pgvector:pg18
export TEST_ADMIN_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres
export PG_DUMP="docker exec mss-pg pg_dump -U postgres"

.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

`tests/test_migrations.py` checks that the migrations produce exactly the schema in
`tests/fixtures/live_schema.sql`, a dump of the reference server's database. Update that file
with each schema change.

## Moving an existing hand-built install to this layout

For a server that already runs `/opt/mail-semantic-search/{api.py,sync.py,venv}` with the
original units:

1. Clone this repository on the server and run `deploy/install.sh` as above, with the same
   `--roundcube-plugins-dir` and `--web-group`, and without `--with-embedding` if an embedding
   service already runs. It keeps `/etc/mail-semantic-search/` as it is, records the existing
   schema as revision `0001` without changing it, replaces the units, moves the plugin folder to
   `/var/backups/mail-semantic-search/`, and restarts the API on the new release.
2. Check: `systemctl status mail-semantic-api.service`,
   `systemctl start mail-semantic-sync.service && journalctl -u mail-semantic-sync.service`,
   and a `~` search in Roundcube.
3. Remove the old `/opt/mail-semantic-search/{api.py,sync.py,schema.sql,venv}` and
   `/tmp/mail-semantic-sync.lock`.

## License

MIT. See [LICENSE](LICENSE).
