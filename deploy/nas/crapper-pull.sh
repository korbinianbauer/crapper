#!/bin/bash
# NAS mirror of crapper: pull a DB snapshot and the large files from the VPS, then upload a manifest
# of everything held here. The VPS deletes its large files one cycle later, only if they are in a
# manifest and identical (offload.py). Nothing is ever deleted on this side.
# Runs in the crapper LXC as user crapper (crapper-pull.timer, daily 23:00 → in the 00:00 ZFS
# snapshot → on the off-site Pi at 03:00).
set -euo pipefail

VPS=webapps@168.119.115.32
DATA=/data/crapper
APP=/opt/crapper
PY=$APP/venv/bin/python
SSH="ssh -i $HOME/.ssh/crapper-vps -o BatchMode=yes"

STATUS=${STATE_DIRECTORY:-/var/lib/crapper-pull}/status.json   # read by crapper-pull-report → HA

mkdir -p "$DATA/archive/images" "$DATA/archive/assets" "$DATA/offload"

# Status of this run, written on every exit (also a failed one: that's the run worth reporting).
started=$(date -Is); stage=start; man=""
write_status() {
  local rc=$1 files=0 vps
  [ -n "$man" ] && [ -f "$man" ] && files=$(grep -vc '^#' "$man" || true)
  # The VPS's own view (disk, large files still there, last offload): also when the pull failed,
  # "null" if the VPS can't be reached or answers garbage.
  vps=$(timeout 120 $SSH -o ConnectTimeout=20 "$VPS" status 2>/dev/null \
        | $PY -c 'import json,sys; print(json.dumps(json.loads(sys.stdin.read())))' 2>/dev/null) || vps=null
  printf '{"started":"%s","finished":"%s","rc":%d,"stage":"%s","manifest":"%s","files":%d,"archive_bytes":%d,"db_bytes":%d,"vps":%s}\n' \
    "$started" "$(date -Is)" "$rc" "$stage" "$(basename "${man:-}")" "$files" \
    "$(du -sb "$DATA/archive" 2>/dev/null | cut -f1 || echo 0)" \
    "$(stat -c %s "$DATA/crapper.db" 2>/dev/null || echo 0)" "${vps:-null}" > "$STATUS.tmp" && mv -f "$STATUS.tmp" "$STATUS"
}
trap 'write_status $?' EXIT

stage=db
# 1. DB: consistent snapshot streamed over SSH, swapped in only if it checks out
$SSH "$VPS" export-db > "$DATA/crapper.db.part"
$PY "$APP/offload.py" check-db "$DATA/crapper.db.part"
mv -f "$DATA/crapper.db.part" "$DATA/crapper.db"

stage=files
# 2. large pictures and page assets (no --delete: what the VPS dropped stays here)
for d in images assets; do
  rsync -rt --partial-dir=.rsync-partial -e "$SSH" \
    "$VPS:$d/" "$DATA/archive/$d/"
done

stage=manifest
# 3. manifest of everything held here → VPS
ts=$(date -u +%Y%m%dT%H%M%SZ)
man="$DATA/offload/manifest-$ts.tsv"
$PY "$APP/offload.py" manifest "$DATA/archive" "$man"
rsync -t -e "$SSH" "$man" "$VPS:"
ls -1 "$DATA"/offload/manifest-*.tsv | head -n -3 | xargs -r rm --

stage=done
echo "crapper pull OK ($ts)"
