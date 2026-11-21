#!/usr/bin/env bash
set -euo pipefail
umask 077

directory=${RUNTIME_DIRECTORY:-/run/harmony-healthcheck}
python=${HARMONY_PYTHON:-/opt/harmony/venv/bin/python}
url=${HARMONY_HEALTH_URL:-http://127.0.0.1:8010/healthz}
mkdir -p -m 700 -- "$directory"
exec 9>"$directory/check.lock"
flock --nonblock 9 || exit 0
state="$directory/state"
previous=ok
if [[ -f "$state" ]]; then
  IFS= read -r previous <"$state"
fi

issues=()
for service in harmony-web harmony-bot harmony-worker; do
  if ! systemctl is-active --quiet "$service.service"; then
    issues+=("$service")
  fi
done
if ! response=$(curl --silent --max-time 5 --max-filesize 8192 --noproxy '*' \
  --write-out '%{http_code}' -- "$url") || [[ "${response: -3}" != 200 ]]; then
  issues+=("healthz недоступен")
elif ! printf '%s' "${response:0:-3}" | "$python" -c 'import json,sys; sys.exit(json.load(sys.stdin).get("status") != "ok")' 2>/dev/null; then
  issues+=("healthz сообщает о сбое")
fi

current=ok
if (( ${#issues[@]} )); then
  current="${issues[*]}"
fi
if [[ "$current" != "$previous" ]]; then
  message="Гармония: $current"
  if [[ "$current" == ok ]]; then
    message="Гармония: OK — восстановлено"
  fi
  if ! "$python" - "$message" <<'PY'
import http.client
import json
import os
import re
import sys

token = os.environ.get("HARMONY_ALERT_BOT_TOKEN", "")
chat = os.environ.get("HARMONY_ALERT_CHAT_ID", "")
if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"-?[0-9]+", chat):
    sys.exit(1)
connection = http.client.HTTPSConnection("api.telegram.org", timeout=5)
try:
    body = json.dumps({"chat_id": chat, "text": sys.argv[1]})
    connection.request("POST", "/bot" + token + "/sendMessage", body, {"Content-Type": "application/json"})
    response = connection.getresponse()
    if response.status != 200 or json.loads(response.read(8192)).get("ok") is not True:
        sys.exit(1)
except (OSError, ValueError, http.client.HTTPException):
    sys.exit(1)
finally:
    connection.close()
PY
  then
    echo "Не удалось отправить технический алерт. Повторим на следующей проверке." >&2
    exit 1
  fi
  printf '%s\n' "$current" >"$state.tmp"
  mv -f -- "$state.tmp" "$state"
fi
if [[ "$current" != ok ]]; then
  printf 'Гармония: %s\n' "$current" >&2
  exit 1
fi
