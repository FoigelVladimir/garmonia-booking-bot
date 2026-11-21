#!/usr/bin/env bash
set -euo pipefail
umask 077

: "${B2B_DATABASE_URL:?Set B2B_DATABASE_URL}"
: "${B2B_WIDGET_DB_PATH:?Set B2B_WIDGET_DB_PATH}"
directory=${HARMONY_BACKUP_DIR:-/var/lib/harmony/backups}
retention=${HARMONY_BACKUP_RETENTION_DAYS:-14}
python=${HARMONY_PYTHON:-/opt/harmony/venv/bin/python}
remote=${HARMONY_BACKUP_REMOTE:-}

[[ "$directory" = /* && "$directory" != / ]] || { echo "Set an absolute backup directory." >&2; exit 2; }
[[ "$retention" =~ ^[1-9][0-9]{0,3}$ ]] || { echo "Backup retention must be a positive number of days." >&2; exit 2; }
[[ -f "$B2B_WIDGET_DB_PATH" ]] || { echo "Pilot database is missing. Initialize the bot first." >&2; exit 1; }
if [[ -n "$remote" ]]; then
  [[ "$remote" =~ ^[[:alnum:]_-]+:.+ ]] || { echo "Set a named rclone remote and path." >&2; exit 2; }
  command -v rclone >/dev/null
fi

mkdir -p -m 700 -- "$directory"
stage=$(mktemp -d "$directory/.partial.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
trap 'exit 1' HUP INT TERM

# libpq reads the connection settings from a private temporary service file.
"$python" - "$stage/postgres.dump" <<'PY'
import os
import subprocess
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict

dsn = os.environ["B2B_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
try:
    options = conninfo_to_dict(dsn)
except ProgrammingError:
    raise SystemExit("Invalid PostgreSQL DSN for backup.") from None
if "service" in options or any(
    value != value.strip() or "\n" in value or "\r" in value for value in options.values()
):
    raise SystemExit("The backup requires a direct DSN with single-line connection values.")
with TemporaryDirectory(prefix="harmony-pg-") as folder:
    service = Path(folder) / "pg_service.conf"
    settings = "".join(f"{key}={value}\n" for key, value in options.items())
    service.write_text("[harmony_backup]\n" + settings, encoding="utf-8")
    env = dict(os.environ, PGSERVICEFILE=str(service), PGSERVICE="harmony_backup")
    subprocess.run(
        ["pg_dump", "--no-password", "--format=custom", "--compress=6", "--file", sys.argv[1]],
        env=env,
        check=True,
    )
PY
"$python" - "$B2B_WIDGET_DB_PATH" "$stage/pilot.sqlite3" <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

source, destination = map(Path, sys.argv[1:])
with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as live:
    with closing(sqlite3.connect(destination)) as backup:
        live.backup(backup)
        if backup.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise SystemExit("SQLite backup integrity check failed")
PY
chmod 600 "$stage/postgres.dump" "$stage/pilot.sqlite3"
backup="harmony-$(date -u +%Y%m%dT%H%M%SZ)-${stage##*.}"
mv -T -- "$stage" "$directory/$backup"

if [[ -n "$remote" ]]; then
  rclone copy --quiet "$directory/$backup" "${remote%/}/$backup"
fi

# Rotate only complete bundles that this script could have created.
find "$directory" -maxdepth 1 -regextype posix-extended -type d \
  -regex '.*/harmony-[0-9]{8}T[0-9]{6}Z-[[:alnum:]]{8}' \
  -mmin "+$((retention * 1440))" -exec rm -rf -- {} +
printf 'Backup saved: %s\n' "$backup"
