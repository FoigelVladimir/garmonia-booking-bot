#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ $# -ne 2 ]]; then
  echo "Usage: restore.sh /path/to/postgres.dump empty_database" >&2
  exit 2
fi
archive=$1
target=$2
[[ -f "$archive" && -r "$archive" ]] || { echo "Cannot read the archive." >&2; exit 2; }
[[ "$target" =~ ^[a-zA-Z_][a-zA-Z0-9_]{0,62}$ ]] || { echo "Invalid target database name." >&2; exit 2; }
pg_restore --list "$archive" >/dev/null

printf 'Restore into database %s. Re-enter the exact name to confirm: ' "$target" >&2
IFS= read -r confirmation
[[ "$confirmation" == "$target" ]] || { echo "Restore cancelled." >&2; exit 1; }

objects=$(psql --no-psqlrc --no-password --dbname="$target" --set=ON_ERROR_STOP=1 -Atc "
    SELECT EXISTS (
      SELECT FROM pg_namespace
      WHERE nspname <> 'public' AND nspname <> 'information_schema' AND left(nspname, 3) <> 'pg_'
      UNION ALL
      SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public'
      UNION ALL
      SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public'
      UNION ALL
      SELECT FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace WHERE n.nspname='public'
    )")
[[ "$objects" == f ]] || { echo "Restore requires an empty database." >&2; exit 1; }
pg_restore --no-password --single-transaction --exit-on-error --no-owner --no-privileges \
  --dbname="$target" "$archive"
echo "PostgreSQL restoration completed."
