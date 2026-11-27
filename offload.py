"""Offload of large files from the primary instance (VPS) to the NAS mirror.

The primary keeps every picture's small variant (archive/images-400/) for good. The NAS pulls the
large pictures (archive/images/), the page assets (archive/assets/) and a DB copy every night and
uploads a *manifest*: the SHA-256 of every file it holds. Here, a file is deleted only if it is listed
in a manifest that is at least MIN_AGE old and not the newest one — so it has been on the NAS through
one whole cycle (00:00 ZFS snapshot, 03:00 pull to the off-site Pi) — and its content matches.

Deleted here:
  * large pictures — only once their small variant exists;
  * photo assets that are ad photos (every URL they were archived under resolves to an archived
    picture, `archive.picture_name`): the archived page then shows that picture instead.
CSS, fonts, SVGs and other site graphics stay.

    python offload.py run [--dry-run]     primary, daily (cron)
    python offload.py export-db           primary: consistent DB copy to stdout (NAS pull)
    python offload.py manifest ROOT OUT   NAS: write the manifest of ROOT/{images,assets}
    python offload.py check-db FILE       NAS: integrity check of a pulled DB copy (exit 1 if bad)
    python offload.py status              primary: disk, large files still here, last run (one JSON
                                          line; the NAS passes it on to Home Assistant)
"""
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone

import db

logger = logging.getLogger('offload')

OFFLOAD_DIR = os.path.join(db.DATA_DIR, 'offload')     # manifests uploaded by the NAS
MIN_AGE = 20 * 3600                                     # s a manifest must be old before it is used
KEEP_MANIFESTS = 3
OFFLOADED = ('images', 'assets')                        # subdirectories of archive/ the NAS holds


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _manifest_time(name: str) -> float | None:
    """manifest-20261128T230000Z.tsv → epoch seconds (the NAS's clock, in the name)."""
    try:
        stamp = name[len('manifest-'):-len('.tsv')]
        return datetime.strptime(stamp, '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _manifests() -> list[tuple[float, str]]:
    try:
        names = os.listdir(OFFLOAD_DIR)
    except OSError:
        return []
    out = [(t, os.path.join(OFFLOAD_DIR, n)) for n in names
           if n.startswith('manifest-') and n.endswith('.tsv') and (t := _manifest_time(n))]
    return sorted(out)


def pick_manifest(now: float | None = None) -> str | None:
    """The newest manifest that is at least MIN_AGE old and is not the newest one overall."""
    now = time.time() if now is None else now
    ms = _manifests()[:-1]
    ok = [p for t, p in ms if now - t >= MIN_AGE]
    return ok[-1] if ok else None


def load_manifest(path: str) -> dict[str, str]:
    """{'images/<name>' | 'assets/<hash>': sha256}. An incomplete file (no END line) is rejected."""
    out, complete = {}, False
    with open(path) as f:
        for line in f:
            line = line.rstrip('\n')
            if line == '#END':
                complete = True
                break
            if not line or line.startswith('#'):
                continue
            rel, sha = line.split('\t')
            out[rel] = sha
    if not complete:
        raise ValueError(f'{path}: incomplete manifest')
    return out


def offloadable_assets() -> set[str]:
    """Photo assets that are ad photos: every URL they were archived under maps to an archived
    picture, so the archived page can show that picture instead."""
    import archive
    import pagearchive
    import sources
    srcs = {}
    with db.get_db() as conn:
        photo = {r[0] for r in conn.execute('SELECT hash, content_type FROM assets')
                 if pagearchive.is_photo_asset(r[1])}
        ok, bad = set(), set()
        for h, url, source in conn.execute(
                '''SELECT va.hash, va.url, l.source FROM version_assets va
                   JOIN listing_versions v ON v.id = va.version_id
                   JOIN listings l ON l.id = v.listing_id'''):
            if h not in photo or h in bad:
                continue
            if source not in srcs:
                try:
                    srcs[source] = sources.get(source)
                except KeyError:
                    srcs[source] = None
            if archive.picture_name(srcs[source], url):
                ok.add(h)
            else:
                bad.add(h)
    return ok - bad


def run(dry_run: bool = False) -> dict:
    import archive
    import pagearchive
    stats = {'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'manifest': None,
             'images_deleted': 0, 'assets_deleted': 0, 'bytes_freed': 0, 'mismatch': 0,
             'no_small': 0, 'dry_run': dry_run}
    path = pick_manifest()
    if path:
        stats['manifest'] = os.path.basename(path)
        held = load_manifest(path)

        def drop(p, rel):
            """Delete *p* if the NAS holds exactly this content (per the manifest)."""
            if held.get(rel) is None:
                return False
            if _sha256(p) != held[rel]:
                stats['mismatch'] += 1
                logger.warning('%s differs from the NAS copy — kept', rel)
                return False
            size = os.path.getsize(p)
            if not dry_run:
                os.remove(p)
            stats['bytes_freed'] += size
            return True

        for name in sorted(os.listdir(archive.IMG_DIR)):
            if name.endswith('.tmp') or f'images/{name}' not in held:
                continue
            if not archive.make_small(name):            # the small file is what stays: never without it
                stats['no_small'] += 1
                continue
            if drop(os.path.join(archive.IMG_DIR, name), f'images/{name}'):
                stats['images_deleted'] += 1
        for h in sorted(offloadable_assets()):
            p = os.path.join(pagearchive.ASSET_DIR, h)
            if os.path.exists(p) and drop(p, f'assets/{h}'):
                stats['assets_deleted'] += 1
        if not dry_run:
            for _, old in _manifests()[:-KEEP_MANIFESTS]:
                os.remove(old)
    stats.update(pending())
    if not dry_run:
        os.makedirs(OFFLOAD_DIR, exist_ok=True)
        tmp = os.path.join(OFFLOAD_DIR, 'status.json.tmp')
        with open(tmp, 'w') as f:
            json.dump(stats, f, indent=1)
        os.replace(tmp, os.path.join(OFFLOAD_DIR, 'status.json'))
    return stats


def status() -> dict:
    """What the NAS reports to Home Assistant about this instance: disk of the data directory, large
    files not yet offloaded, and the last offload run (offload/status.json, None before the first)."""
    disk = shutil.disk_usage(db.DATA_DIR)
    try:
        with open(os.path.join(OFFLOAD_DIR, 'status.json')) as f:
            last = json.load(f)
    except (OSError, ValueError):
        last = None
    return {'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'disk': {'total': disk.total, 'used': disk.used, 'free': disk.free},
            **pending(), 'last_run': last}


def pending() -> dict:
    """Large pictures still on this instance (= not yet offloaded), with their size."""
    import archive
    n = size = 0
    try:
        for e in os.scandir(archive.IMG_DIR):
            if e.is_file() and not e.name.endswith('.tmp'):
                n += 1
                size += e.stat().st_size
    except OSError:
        pass
    return {'large_pending': n, 'large_pending_bytes': size}


def export_db(out=None):
    """Consistent snapshot of the live DB (SQLite backup API) written to *out* in chunks. The copy
    goes to a RAM-backed temp file (/dev/shm), so the export needs no disk space on the primary and
    only one DB-sized copy of memory."""
    import tempfile
    out = out or sys.stdout.buffer
    shm = '/dev/shm' if os.path.isdir('/dev/shm') else None
    with tempfile.NamedTemporaryFile(dir=shm, prefix='crapper-export-') as t:
        src = sqlite3.connect(f'file:{db.DB_PATH}?mode=ro', uri=True)
        dst = sqlite3.connect(t.name)
        src.backup(dst)
        src.close()
        dst.close()
        t.seek(0)
        for chunk in iter(lambda: t.read(1 << 20), b''):
            out.write(chunk)
    out.flush()


def write_manifest(root: str, out: str):
    """NAS side: SHA-256 of every file under ROOT/images and ROOT/assets → OUT (atomic, ends with
    '#END'). Hashes are cached by (size, mtime) in ROOT/.manifest-cache.json."""
    cache_path = os.path.join(root, '.manifest-cache.json')
    try:
        with open(cache_path) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    new_cache, lines = {}, []
    for sub in OFFLOADED:
        d = os.path.join(root, sub)
        if not os.path.isdir(d):
            continue
        for e in os.scandir(d):
            if not e.is_file() or e.name.startswith('.'):
                continue
            st = e.stat()
            rel = f'{sub}/{e.name}'
            c = cache.get(rel)
            sha = c[2] if c and c[0] == st.st_size and c[1] == st.st_mtime_ns else _sha256(e.path)
            new_cache[rel] = [st.st_size, st.st_mtime_ns, sha]
            lines.append(f'{rel}\t{sha}\n')
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    tmp = out + '.tmp'
    with open(tmp, 'w') as f:
        f.write(f'# crapper NAS manifest {datetime.now(timezone.utc).isoformat(timespec="seconds")}\n')
        f.writelines(sorted(lines))
        f.write('#END\n')
    os.replace(tmp, out)
    with open(cache_path + '.tmp', 'w') as f:
        json.dump(new_cache, f)
    os.replace(cache_path + '.tmp', cache_path)
    print(f'{len(lines)} files in {out}')


def main(argv):
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)-8s %(name)s — %(message)s')
    cmd = argv[1] if len(argv) > 1 else ''
    if cmd == 'run':
        print(json.dumps(run(dry_run='--dry-run' in argv), indent=1))
    elif cmd == 'status':
        print(json.dumps(status()))
    elif cmd == 'export-db':
        export_db()
    elif cmd == 'manifest' and len(argv) == 4:
        write_manifest(argv[2], argv[3])
    elif cmd == 'check-db' and len(argv) == 3:
        c = sqlite3.connect(f'file:{argv[2]}?mode=ro', uri=True)
        ok = c.execute('PRAGMA quick_check').fetchone()[0] == 'ok' and \
            c.execute("SELECT count(*) FROM sqlite_master WHERE name = 'listings'").fetchone()[0] == 1
        print('ok' if ok else 'BAD', argv[2])
        return 0 if ok else 1
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
