# Deploying the BBC Explorer on Linux

The server runs only `explorer.py` and `static/` from this repository. It uses the Python
standard library (3.9+) and needs no secrets or environment file; all runtime settings are
command-line arguments.

The files in this directory are examples. Copy them into place and adjust them for your server.
Do not commit the installed configuration, databases, logs or backups.

- `bbc-explorer.service.example`: hardened systemd service, with resource limits.
- `Caddyfile.example`: HTTPS reverse proxy. Replace `explorer.example.org` with your domain.
  The optional mobile wallet gateway route is commented out; it is a separate service.

## New installation

Run these commands from the root of the repository as root:

```sh
useradd --system --user-group --no-create-home --shell /usr/sbin/nologin bbc-explorer
install -d -m 0755 /opt/bbc-explorer /opt/bbc-explorer/static
install -m 0644 explorer.py /opt/bbc-explorer/explorer.py
install -m 0644 static/index.html static/app.js /opt/bbc-explorer/static/

install -m 0644 deploy/bbc-explorer.service.example /etc/systemd/system/bbc-explorer.service
systemctl daemon-reload
systemctl enable --now bbc-explorer.service

install -d -o caddy -g caddy -m 0750 /var/log/caddy
# On a server whose Caddyfile already serves other sites, merge this site into it instead.
install -m 0644 deploy/Caddyfile.example /etc/caddy/Caddyfile
# Edit /etc/caddy/Caddyfile and replace explorer.example.org before continuing.
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl reload caddy
```

The node RPC must be on loopback at the address given by `--node`. Keep the explorer itself
bound to 127.0.0.1 behind the proxy. Adjust the resource limits to the size of the server.

## Updating an existing installation

```sh
python3 -m unittest tests.test_explorer -v

backup=/root/bbc-explorer-backup-$(date -u +%Y%m%dT%H%M%SZ)
install -d -m 0700 "$backup"
cp -a /opt/bbc-explorer "$backup/opt-bbc-explorer"
cp -a /etc/systemd/system/bbc-explorer.service "$backup/"

systemctl stop bbc-explorer.service
python3 - "$backup" <<'PY'
import sqlite3, sys
src = sqlite3.connect("/var/lib/bbc-explorer/explorer.db")
dst = sqlite3.connect(sys.argv[1] + "/explorer.db")
src.backup(dst)
dst.close()
src.close()
PY

install -m 0644 explorer.py /opt/bbc-explorer/explorer.py
install -m 0644 static/index.html static/app.js /opt/bbc-explorer/static/
systemctl start bbc-explorer.service

curl -s http://127.0.0.1:8080/api/status
journalctl -u bbc-explorer.service -n 100 --no-pager
```

Keep the existing systemd unit and Caddyfile unless you intend to change the server
configuration. On first start, the explorer migrates an existing database in place. Upgrading
from schema version 2 to 3 backfills token and NFT data, including NFTs created through
contracts.

To roll back, stop `bbc-explorer.service`, restore the previous `explorer.py` and `static/`
files, and restore the database backup if the schema changed, keeping the database owned by
`bbc-explorer`. Then start only `bbc-explorer.service`.

## Missing-transaction repair

The repair is built into `explorer.py`; there is no separate cron job or systemd timer.
On its first completed indexing pass after startup, and then on the first completed pass more
than 300 seconds after the previous check, the indexer compares each block's transaction count
(`blocks.ntx`) with the number of rows in `txs`. `Indexer.repair_missing_txs()` processes up to
20 mismatched blocks per check. It verifies the block hash and transaction count against the
node and indexes only the transactions that are missing. If the block changed, it leaves it to
the normal reorg handling.

`/api/status` reports `tx_index_mismatches`: `null` before the first check, then a list of
remaining mismatches (empty when the counts agree). `journalctl -u bbc-explorer.service` shows
`consistency:` lines for repaired blocks. Restarting only the explorer service runs the check
again on startup; back up the database first.
