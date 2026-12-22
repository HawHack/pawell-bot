#!/bin/bash
set -euo pipefail
cd /opt/bot/pawell-bot
repo=HawHack/pawell-bot
state=/var/lib/pawell-update
mkdir -p "$state"
exec 9>"$state/lock"
flock -n 9 || exit 0
systemctl is-active --quiet pawell-bot || exit 0
sha=$(git -C "$state" ls-remote "https://github.com/$repo.git" refs/heads/main | cut -f1)
[[ $sha =~ ^[0-9a-f]{40}$ ]]
[[ $(cat "$state/current" 2>/dev/null || true) != "$sha" ]] || exit 0
[[ $(cat "$state/bad" 2>/dev/null || true) != "$sha" ]] || exit 1
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
curl -fsS --max-time 25 "https://api.github.com/repos/$repo/actions/workflows/check.yml/runs?branch=main&event=push&head_sha=$sha" > "$stage/check"
python3 -I -c 'import json,sys
runs=json.load(sys.stdin)["workflow_runs"]
sys.exit(0 if runs and runs[0]["head_sha"]==sys.argv[1] and runs[0]["conclusion"]=="success" else 1)' "$sha" < "$stage/check" || exit 0
files=(bot.py vk_local.py max_relay.py production.py control.py Pawell-RAG.jsonl)
for f in "${files[@]}"; do
  curl -fsS --max-time 30 "https://raw.githubusercontent.com/$repo/$sha/$f" -o "$stage/$f"
  test -s "$stage/$f"
done
backup=$(mktemp -d "$state/backup.XXXXXXXX")
for f in "${files[@]}"; do [[ -f "$f" && ! -L "$f" ]]; cp --no-dereference -- "$f" "$backup/$f"; done
rollback(){
  systemctl stop pawell-bot
  for f in "${files[@]}"; do install -T -m644 "$backup/$f" "$f"; done
  echo "$sha" > "$state/bad"
  systemctl start pawell-bot
  exit 1
}
systemctl stop pawell-bot
for f in "${files[@]}"; do install -T -m644 "$stage/$f" "$f" || rollback; done
systemctl start pawell-bot || rollback
for attempt in {1..24}; do
  sleep 5
  if curl -fsS --max-time 3 http://127.0.0.1:8081/health >/dev/null; then
    echo "$sha" > "$state/current"
    exit 0
  fi
done
rollback
