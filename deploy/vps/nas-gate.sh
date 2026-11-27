#!/bin/sh
# Forced command for the NAS mirror's SSH key on the VPS (~webapps/.ssh/authorized_keys):
#   command="/var/www/crapper/deploy/vps/nas-gate.sh",restrict ssh-ed25519 AAAA... crapper-nas-mirror
# The key can do exactly these things:
#   export-db          stream a consistent DB snapshot (offload.py export-db)
#   status             disk usage + offload state as one JSON line (offload.py status)
#   rsync download     read-only, below archive/ (images/, assets/)
#   rsync upload       write-only into offload/ (the NAS manifests), no deletes
# It can never delete anything itself: the VPS decides that (offload.py run).
APP=/var/www/crapper
case "$SSH_ORIGINAL_COMMAND" in
  export-db)
    cd "$APP" && exec venv/bin/python offload.py export-db ;;
  status)
    cd "$APP" && exec venv/bin/python offload.py status ;;
  "rsync --server --sender "*)
    exec /usr/bin/rrsync -ro "$APP/archive" ;;
  "rsync --server "*)
    mkdir -p "$APP/offload"
    exec /usr/bin/rrsync -wo -no-del "$APP/offload" ;;
  *)
    echo "nas-gate: command not allowed" >&2
    exit 1 ;;
esac
