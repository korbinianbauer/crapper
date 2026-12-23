import difflib
import hashlib
import hmac
import io
import json
import zipfile
import re
import logging
import math
import os
import secrets
import statistics
import subprocess
import sys
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import wraps

from bs4 import BeautifulSoup
from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template,
                   request, send_from_directory, session, url_for)

import archive
import pagearchive
import db
import ml
import priceindex
import sources
from poller import poll_trackers
from sources.base import FetchFailed, RateLimited

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', '')
if not app.secret_key:
    # Personal single-user app: fall back to an ephemeral key so it still boots
    # without SECRET_KEY set (sessions reset on restart). Set SECRET_KEY in prod.
    app.secret_key = secrets.token_hex(32)
    logger.warning('SECRET_KEY not set — using an ephemeral key (sessions reset on restart)')

_ADMIN_USER = os.environ.get('CRAPPER_USER', 'admin')
_ADMIN_PASSWORD = os.environ.get('CRAPPER_PASSWORD', '')
if not _ADMIN_PASSWORD:
    logger.warning('CRAPPER_PASSWORD not set — login will always fail')

db.init_db()

# 'primary' (VPS: polls, keeps only small images) or 'mirror' (NAS: read-only copy of the primary's
# DB and full-size files, pulled daily — no poller, no writes from the UI).
ROLE = os.environ.get('CRAPPER_ROLE', 'primary')
MIRROR = ROLE == 'mirror'


# ── file logging ──────────────────────────────────────────────────────────────

_DIR = os.path.dirname(os.path.abspath(__file__))
_file_handler = logging.FileHandler(os.path.join(_DIR, 'app.log'))
_file_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)-8s %(name)s — %(message)s'))
logging.getLogger().addHandler(_file_handler)


# ── poll process management ───────────────────────────────────────────────────

def _ensure_poll_running():
    pidfile = os.path.join(_DIR, 'poll.pid')
    try:
        with open(pidfile) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return  # already running
    except (OSError, ValueError):
        pass
    with open(os.path.join(_DIR, 'poll.log'), 'a') as log_fh:
        subprocess.Popen(
            [sys.executable, os.path.join(_DIR, 'poll.py')],
            cwd=_DIR, stdout=log_fh, stderr=subprocess.STDOUT,
        )
    logger.info('Started poll.py process')


if not MIRROR:
    _ensure_poll_running()


@app.before_request
def _mirror_read_only():
    if MIRROR and request.method == 'POST' and request.endpoint not in ('login', 'logout'):
        return Response('Read-only mirror: changes are made on the primary instance.', 403,
                        mimetype='text/plain')


app.jinja_env.globals['mirror'] = MIRROR


# ── CSRF ──────────────────────────────────────────────────────────────────────

def _csrf_token() -> str:
    if '_csrf' not in session:
        session['_csrf'] = secrets.token_hex(16)
    return session['_csrf']

app.jinja_env.globals['csrf_token'] = _csrf_token


def csrf_protect(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.form.get('_csrf') or request.headers.get('X-CSRF-Token') or ''
        expected = session.get('_csrf', '')
        if not expected or not hmac.compare_digest(token, expected):
            abort(403)
        return f(*args, **kwargs)
    return decorated


# ── rate limiting / auth ────────────────────────────────────────────────────────

_login_attempts: dict[str, list[float]] = defaultdict(list)
_RATE_LIMIT_WINDOW = 300
_RATE_LIMIT_MAX = 10


def _is_rate_limited(ip: str) -> bool:
    now = time.monotonic()
    recent = [t for t in _login_attempts[ip] if now - t < _RATE_LIMIT_WINDOW]
    _login_attempts[ip] = recent
    return len(recent) >= _RATE_LIMIT_MAX


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('logged_in'):
            return redirect(url_for('login', next=request.path))
        return f(*args, **kwargs)
    return decorated


@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'POST':
        ip = request.remote_addr or ''
        if _is_rate_limited(ip):
            error = 'Too many attempts. Try again later.'
        else:
            u = request.form.get('username', '')
            p = request.form.get('password', '')
            user_ok = hmac.compare_digest(u, _ADMIN_USER)
            pass_ok = bool(_ADMIN_PASSWORD) and hmac.compare_digest(p, _ADMIN_PASSWORD)
            if user_ok and pass_ok:
                session['logged_in'] = True
                next_url = request.args.get('next') or url_for('index')
                if not next_url.startswith('/') or next_url.startswith('//'):
                    next_url = url_for('index')
                return redirect(next_url)
            _login_attempts[ip].append(time.monotonic())
            error = 'Invalid username or password.'
    return render_template('login.html', error=error)


@app.route('/logout', methods=['POST'])
@csrf_protect
def logout():
    session.clear()
    return redirect(url_for('index'))


# ── refresh tracking ────────────────────────────────────────────────────────────

_active_refreshes: set[int] = set()     # trackers of the running manual poll
_refresh_lock = threading.Lock()


def _start_refresh(trackers: list[dict], force: bool = False) -> bool:
    """Start a manual poll of *trackers*: one thread per source, each one poll over
    that source's trackers (shared, prioritised ad-page queue). Only one manual poll
    runs at a time — returns False if one is running, unless *force* (the initial
    poll of a newly added tracker). Sources are paced across threads/processes."""
    with _refresh_lock:
        if _active_refreshes and not force:
            return False
        _active_refreshes.update(t['id'] for t in trackers)
    by_source: dict[str, list[dict]] = {}
    for t in trackers:
        by_source.setdefault(t['source'], []).append(t)
    for group in by_source.values():
        def _run(group=group):
            try:
                poll_trackers(group)
            except Exception as e:
                logger.error('Refresh failed for trackers %s: %s', [t['id'] for t in group], e)
            finally:
                with _refresh_lock:
                    _active_refreshes.difference_update(t['id'] for t in group)
        threading.Thread(target=_run, daemon=True).start()
    return True


# ── index ───────────────────────────────────────────────────────────────────────

GONE_HIDE_DAYS = 7          # vanished listings are hidden by default after this long
MIN_INDEX_PRICE = 5.0       # ignore placeholder prices (1 €, 0 €) in the index


def _median_price(cards: list[dict]) -> float | None:
    """Median current numeric price of the *active* listings (price level, as
    opposed to the chain-linked index which measures price movement)."""
    prices = [c['current_price_num'] for c in cards
              if c['active'] and c['current_price_num'] is not None
              and c['current_price_num'] >= MIN_INDEX_PRICE]
    return statistics.median(prices) if prices else None


_ESTATE_URL = re.compile(r'(wohnung|haus)-(mieten|kaufen)')


def _is_estate(trackers: list[dict]) -> bool:
    """An enabled flat/house search among `trackers` (a tracker or a group with its members)?"""
    return any(t['enabled'] and _ESTATE_URL.search(t.get('url') or '') for t in trackers)


def _price_index(items: list[dict], fair_map: dict, today: date | None = None,
                 gap_days: set[str] | None = None, stored: dict | None = None, base: str | None = None,
                 start: str | None = None) -> dict:
    """Chart data of a tracker: hedonic price index of new listings (left axis) + median asking price (right axis).

    `index` comes from the table `price_index` (`stored`: day → raw value, written after each poll and
    corrected retroactively, see priceindex.py); without stored values it is computed on the fly. It is
    divided by its value on the base day `base` (setting `price_index_base`), so that day = 1 (100 %).
    With `start` (ISO date) the chart begins on that day (real-estate trackers: the base day).
    `median` is the median asking price of the listings alive that day (prices forward-filled
    between observations; a listing counts until the day it was last seen).
    Returns `{'points': [{'t', 'index', 'median'}], 'trained': ['YYYY-MM-DD', …]}`."""
    today = today or date.today()
    gap_days = gap_days or set()
    if stored:
        idx = stored
        trained = sorted({(fair_map[it['id']].get('trained_at') or '')[:10] for it in items
                          if fair_map.get(it['id']) and fair_map[it['id']].get('raw')
                          and fair_map[it['id']].get('trained_at')})
    else:       # not stored yet (new tracker): listings of a tracker's first poll are never "new"
        stock = priceindex.initial_stock()
        live, trained = priceindex.index_by_day([dict(it, stock=it['id'] in stock) for it in items], fair_map, today)
        idx = {d: v[0] for d, v in live.items()}
    idx = priceindex.rebase(idx, base)
    raw = []                                       # (start, end, [(day, price)]) for the median
    for it in items:
        pts = [(date.fromisoformat(h['t'][:10]), h['price']) for h in it['history'] if h['price'] is not None]
        if pts:
            end = today if it.get('active', True) else \
                min(today, date.fromisoformat((it.get('last_seen') or '')[:10] or today.isoformat()))
            raw.append((pts[0][0], max(end, pts[0][0]), pts))
    firsts = [pts[0][0] for _, _, pts in raw] + [date.fromisoformat(d) for d in idx]
    if not firsts:
        return {'points': [], 'trained': []}
    first = min(firsts)
    days = [first + timedelta(d) for d in range((today - first).days + 1)]

    def at(pts, day, cache):
        i = cache[0]
        while i + 1 < len(pts) and pts[i + 1][0] <= day:
            i += 1
        cache[0] = i
        return pts[i][1] if pts[i][0] <= day else None

    def med(vals):
        v = [x for x in vals if x is not None and x >= MIN_INDEX_PRICE]
        return statistics.median(v) if v else None

    rc = [[0] for _ in raw]
    out = []
    for day in days:
        prices = [at(pts, day, c) for (start, end, pts), c in zip(raw, rc) if start <= day <= end]
        iso = day.isoformat()
        out.append({'t': iso, 'index': idx.get(iso),
                    'median': None if iso in gap_days else med(prices)})
    if start:
        out = [p for p in out if p['t'] >= start]
        trained = [d for d in trained if d >= start]
    while out and out[0]['index'] is None and out[0]['median'] is None:
        out.pop(0)
    return {'points': out, 'trained': trained}


def _fair_offer(fair_warm, eff, price):
    """Fair asking price: the fair (normalised) Warmmiete minus everything that is added on top
    of the asking price to normalise it (Nebenkosten, Heizung, Strom, Internet, Stellplatz …)."""
    if not fair_warm or eff is None or not price:
        return None
    v = fair_warm - (eff - price)
    return _round_display(v) if v > 0 else None


def _rent_bars(rb, fair_warm, wf):
    """Two stacked bars for the archive page: actual (Kaltmiete + Nebenkosten = normalised Warmmiete,
    flags at the amounts stated in the ad) and fair (fair Kaltmiete + the same Nebenkosten = fair
    normalised Warmmiete). Widths in % of the longer bar."""
    nk = sum(p['eur'] for p in rb['parts'])
    fair_kalt = fair_warm - nk if fair_warm else None
    scale = max(rb['total'], fair_warm or 0)

    def per_m2(v):
        return '{:.2f}'.format(v / wf).replace('.', ',') if wf and v and v > 0 else None

    def row(kind, label, kalt, kalt_label, total, total_label, flags=()):
        segs = [{'key': kind, 'label': kalt_label, 'eur': kalt, 'assumed': False}] + rb['parts']
        segs = [dict(s, pct=max(s['eur'], 0) / scale * 100) for s in segs]
        out_flags, last = [], None
        for f in flags:
            pct = f['eur'] / scale * 100
            lane = 1 if last is not None and abs(pct - last[0]) < 22 and last[1] == 0 else 0
            out_flags.append(dict(f, pct=pct, lane=lane, m2=per_m2(f['eur'])))
            last = (pct, lane)
        return {'label': label, 'kalt': kalt, 'kalt_label': kalt_label, 'kalt_m2': per_m2(kalt), 'total': total,
                'total_label': total_label, 'total_m2': per_m2(total), 'segs': segs, 'flags': out_flags,
                'lanes': 1 + max((f['lane'] for f in out_flags), default=-1)}

    rows = [row('kalt', 'Angebot', rb['kalt'], 'Kaltmiete (geschätzt)' if rb['kalt_est'] else 'Kaltmiete',
                rb['total'], 'normierte Warmmiete', rb['flags'])]
    if fair_kalt and fair_kalt > 0:
        rows.append(row('fair', 'Angemessen', fair_kalt, 'Angemessene Kaltmiete', fair_warm,
                        'angemessene normierte Warmmiete'))
    return {'rows': rows, 'parts': rb['parts'], 'fair_missing': not (fair_kalt and fair_kalt > 0),
            'any_assumed': rb['kalt_est'] or any(p['assumed'] for p in rb['parts'])}


def _round_display(x):
    """Display rounding of a fair price: two digits plus one digit that is 0 or 5
    (978 -> 980, 1234 -> 1250, 245678 -> 245000)."""
    if not x or x <= 0:
        return x
    step = 5 * 10 ** (int(math.floor(math.log10(x))) - 2)
    return int(round(x / step) * step) if step >= 1 else round(x)


_STEMS_CACHE: dict = {'mtime': None, 'stems': {}}


def _archive_stems() -> dict[str, str]:
    """sha1 stem → file name of every archived picture, large or small file only (re-read when
    one of the directories changes)."""
    def listing(d):
        try:
            return os.stat(d).st_mtime_ns, os.listdir(d)
        except OSError:
            return None, []
    (m1, large), (m2, small) = listing(archive.IMG_DIR), listing(archive.SMALL_DIR)
    if _STEMS_CACHE['mtime'] != (m1, m2):
        stems = {os.path.splitext(f[:-5])[0]: f[:-5] for f in small if f.endswith('.webp')}
        stems.update((os.path.splitext(f)[0], f) for f in large)
        _STEMS_CACHE['stems'] = stems
        _STEMS_CACHE['mtime'] = (m1, m2)
    return _STEMS_CACHE['stems']


def _best_image_file(l, stems: dict, srcs: dict) -> str | None:
    """Source for the card thumbnail: the large variant of the ad's picture if archived (search cards
    only carry a tiny one), else the archived card file."""
    src, url = srcs.get(l['source']), l['image_url']
    if src and url:
        try:
            if name := stems.get(hashlib.sha1(src.full_image_url(url).encode()).hexdigest()):
                return name
        except Exception:
            pass
    return l['image_file']


@app.route('/', defaults={'tracker_id': None})
@app.route('/tracker/<int:tracker_id>')
def index(tracker_id):
    """Front page. `/tracker/<id>` is the same page with that tracker's detail
    view open, so browser history and shareable URLs reflect where you are."""
    trackers = db.get_trackers()
    if tracker_id is not None and not any(t['id'] == tracker_id for t in trackers):
        abort(404)
    listings = db.get_all_listings()
    history = db.get_price_history_map()
    memberships = db.get_tracker_memberships()
    fair_map = db.get_fair_price_map()

    source_names = {s.name: s.display_name for s in sources.all_sources()}

    gone_cutoff = (datetime.utcnow() - timedelta(days=GONE_HIDE_DAYS)).isoformat()
    stems = _archive_stems()
    srcs = {s.name: s for s in sources.all_sources()}
    cards: dict[int, dict] = {}
    for l in listings:
        hist = history.get(l['id'], [])
        latest = next((h for h in reversed(hist) if h['price_text']), None)
        latest_num = next((h for h in reversed(hist) if h['price'] is not None), None)
        types = (l['tracker_types'] or '').split(',')
        fair = fair_map.get(l['id'])
        price_num = latest_num['price'] if latest_num else None
        fair_price = fair_delta = eff_price = fair_offer = None
        if fair:
            fair_price = _round_display(fair['fair_price'])
            # rents are compared as normalised Warmmiete (incl. Heizung, Strom, Internet, … see ml.effective_price)
            eff = ml.effective_price(price_num, fair.get('cost'), fair['features'], fair.get('assume'),
                                     ml.cost_models_for(fair.get('model_id')))
            if eff is not None and price_num and eff != price_num:
                eff_price = round(eff)
                fair_offer = _fair_offer(fair_price, eff, price_num)
            if price_num and ml.is_plausible(price_num, fair['features'], fair['per'], fair.get('per_range')):
                # rating = asking price vs. fair asking price (without cost items: vs. fair price)
                fair_offer = fair_offer or fair_price
                fair_delta = round((price_num / fair_offer - 1) * 100)   # + = above fair
        cards[l['id']] = {
            'id': l['id'],
            'source': l['source'],
            'source_name': source_names.get(l['source'], l['source']),
            'tracker_labels': l['tracker_labels'] or '—',
            'is_search': 'search' in types,
            'is_listing': 'listing' in types,
            'ad_id': l['ad_id'],
            'url': l['url'],
            'title': l['title'] or '(untitled)',
            'location': l['location'],
            'image_url': l['image_url'],
            'image_file': _best_image_file(l, stems, srcs),
            'active': bool(l['active']),
            # gone for more than a week → hidden in tracker views unless asked for
            'stale_gone': not l['active'] and (l['last_seen'] or '') < gone_cutoff,
            'first_seen': l['first_seen'],
            'last_seen': l['last_seen'],
            'current_price': latest['price_text'] if latest else '—',
            'current_price_num': price_num,
            'fair_price': fair_price,
            'fair_delta': fair_delta,
            'eff_price': eff_price,
            'fair_offer': fair_offer,
            'history': [
                {'t': h['observed_at'], 'price': h['price'], 'label': h['price_text']}
                for h in hist
            ],
        }

    counts = db.get_tracker_listing_counts()
    problems = db.get_price_problems()
    gaps = db.get_gap_days()
    stored_idx = db.get_price_index()
    idx_base = priceindex.base_day()
    tracker_cards = []
    for t in trackers:
        t['listing_count'] = counts.get(t['id'], 0)
        t['source_name'] = source_names.get(t['source'], t['source'])

        members = [m for m in trackers if m.get('parent_id') == t['id']] if t['type'] == 'group' else []
        if members:
            t['source_name'] = ' + '.join(dict.fromkeys(
                source_names.get(m['source'], m['source']) for m in members))
            t['listing_count'] = len({i for m in members for i in memberships.get(m['id'], [])})
        ids = list(dict.fromkeys(lid for tid in ([t['id']] + [m['id'] for m in members])
                                 for lid in memberships.get(tid, []) if lid in cards))
        tcards = [cards[i] for i in ids]
        prices = [c['current_price_num'] for c in tcards if c['current_price_num'] is not None]
        active = sum(1 for c in tcards if c['active'])
        tracker_cards.append({
            'id': t['id'],
            'enabled': bool(t['enabled']),
            'source_name': t['source_name'],
            'label': t['label'],
            'type': t['type'],
            'url': t['url'],
            'listing_ids': ids,
            'listing_count': len(tcards),
            'active_count': active,
            'gone_count': len(tcards) - active,
            'avg_price': sum(prices) / len(prices) if prices else None,
            'min_price': min(prices) if prices else None,
            'max_price': max(prices) if prices else None,
            'median_price': _median_price(tcards),
            'parent_id': t.get('parent_id'),
            'member_ids': [m['id'] for m in members],
            'price_problem': problems.get(t['id']) or next(
                (problems[m['id']] for m in members if m['id'] in problems), None),
            'trend': _price_index([cards[i] for i in ids], fair_map,
                                  gap_days=set().union(*(gaps.get(i, set()) for i in [t['id']] + [m['id'] for m in members])),
                                  stored=stored_idx.get(t['id']), base=idx_base,
                                  start=idx_base if _is_estate([t] + members) else None),
        })

    hidden = [{
        'id': l['id'],
        'source_name': source_names.get(l['source'], l['source']),
        'title': l['title'] or '(untitled)',
        'url': l['url'],
        'location': l['location'],
    } for l in db.get_hidden_listings()]

    return render_template(
        'index.html',
        trackers=trackers,
        tracker_cards=tracker_cards,
        cards=cards,
        hidden_listings=hidden,
        listing_count=len(cards),
        active_count=sum(1 for c in cards.values() if c['active']),
        gone_count=sum(1 for c in cards.values() if not c['active']),
        refreshing=list(_active_refreshes),
        open_tracker=tracker_id,
    )


@app.route('/archive/thumb/<path:name>')
def archive_thumb(name):
    """Card thumbnail (256 px) of an archived image; falls back to the original if none can be made."""
    path = archive.thumbnail(name)
    if path is None:
        return _send_image(name, max_age=86400)
    return send_from_directory(archive.THUMB_DIR, os.path.basename(path), max_age=86400 * 30)


def _send_image(name, max_age):
    """An archived picture: the large file, or the small variant once the large one is offloaded."""
    path = archive.image_path(name)
    if path is None:
        abort(404)
    resp = send_from_directory(os.path.dirname(path), os.path.basename(path), max_age=max_age)
    if path.endswith('.webp'):
        resp.headers['Content-Type'] = 'image/webp'
    return resp


@app.route('/archive/img/<path:name>')
def archive_image(name):
    return _send_image(name, max_age=86400 * 30)


@app.route('/archive/asset/<h>')
def archive_asset(h):
    if not re.fullmatch(r'[0-9a-f]{40}', h):
        abort(404)
    got = pagearchive.read_asset(h)
    if not got:
        abort(404)
    data, ctype = got
    if ctype == 'text/css':
        data = pagearchive.resolve_tokens(data, '//' + request.host + '/')
        ctype += '; charset=utf-8'
    return Response(data, mimetype=None, content_type=ctype, headers={
        'Cache-Control': 'public, max-age=31536000, immutable',
        'Access-Control-Allow-Origin': '*',      # fonts from the sandboxed (opaque-origin) page
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "sandbox; default-src 'none'; style-src 'unsafe-inline'"})


@app.route('/listing/<int:listing_id>/versions')
@login_required
def listing_versions(listing_id):
    return jsonify(db.get_versions(listing_id))


@app.route('/listing/<int:listing_id>/images')
def listing_images(listing_id):
    """Photos of the newest archived version for the card gallery (archived file if we have it)."""
    listing = db.get_listing(listing_id)
    if not listing:
        abort(404)
    src = sources.get(listing['source'])
    for v in db.get_versions(listing_id):                       # newest first
        urls = db.get_version_images(listing_id, v['version']) or ([v['image_url']] if v['image_url'] else [])
        if urls:
            break
    else:
        urls = []
    photos = {}
    for u in urls:
        if 'logo-kleinanzeigen' in u:            # site placeholder, not a photo
            continue
        photos.setdefault(src.full_image_url(u), []).append(u)
    out = []
    for full, variants in photos.items():
        name = next(filter(None, (archive.local_name(u) for u in [full, *variants])), None)
        out.append('/archive/img/' + name if name else full)
    resp = jsonify(out)
    resp.headers['Cache-Control'] = 'public, max-age=300'
    return resp


@app.route('/listing/<int:listing_id>/export.zip')
@login_required
def listing_export(listing_id):
    """ZIP with everything about one ad: full-size photos, title, text, extracted metadata
    and the normalised / fair prices as JSON."""
    listing = db.get_listing(listing_id)
    if not listing:
        abort(404)
    versions = db.get_versions(listing_id)                      # newest first
    if not versions:
        abort(404)
    cur = versions[0]
    src = sources.get(listing['source'])
    prices = db.get_price_history(listing_id)
    fair = _fair_info(listing_id, prices)
    photos = {}
    for u in db.get_version_images(listing_id, cur['version']) or ([cur['image_url']] if cur['image_url'] else []):
        if 'logo-kleinanzeigen' in u:
            continue
        photos.setdefault(src.full_image_url(u), []).append(u)
    buf = io.BytesIO()
    files = []
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for n, (full, variants) in enumerate(photos.items(), 1):
            name = next(filter(None, (archive.local_name(u) for u in [full, *variants])), None) \
                or archive.download_image(full)
            path = archive.image_path(name)
            if path:
                arc = 'images/%02d%s' % (n, os.path.splitext(path)[1])
                z.write(path, arc)
                files.append(arc)
        data = {
            'id': listing['id'], 'source': listing['source'], 'ad_id': listing.get('ad_id'),
            'url': listing['url'], 'title': cur['title'], 'location': cur['location'],
            'description': cur['description'], 'version': cur['version'], 'fetched_at': cur['fetched_at'],
            'price_history': [{'t': p['observed_at'], 'price': p['price'], 'label': p['price_text']} for p in prices],
            'images': files,
            'metadata': dict(fair['features']) if fair else None,
            'cost': fair['cost'] if fair else None,
            'normalised_warm_rent': round(fair['eff']) if fair and fair['eff'] else None,
            'fair_warm_rent': fair['fair_price_disp'] if fair else None,
            'fair_offer_price': fair['fair_offer'] if fair else None,
            'current_price': fair['current'] if fair else None,
        }
        z.writestr('listing.json', json.dumps(data, ensure_ascii=False, indent=2, default=str))
        z.writestr('text.txt', '%s\n\n%s\n\n%s\n' % (cur['title'] or '', cur['location'] or '', cur['description'] or ''))
    buf.seek(0)
    return Response(buf.getvalue(), mimetype='application/zip', headers={
        'Content-Disposition': 'attachment; filename="anzeige-%s-%s.zip"' % (listing['source'], listing_id)})


def _fair_info(listing_id, prices):
    """Fair-price details of a listing (None without a prediction): normalised rent `eff`,
    fair price, fair offer, delta, facts …"""
    fair = db.get_fair_price(listing_id)
    if not fair:
        return None
    cur_price = next((p['price'] for p in reversed(prices) if p['price'] is not None), None)
    fair['current'] = cur_price
    fair['plausible'] = ml.is_plausible(cur_price, fair['features'], fair['metrics'].get('per'), fair['per_range'])
    fair['eff'], fair['eff_parts'] = ml.effective_breakdown(cur_price, fair.get('cost'), fair['features'],
                                                           fair['metrics'].get('cost_assumptions'),
                                                           ml.cost_models_for(fair['model_id']))
    if not fair['eff_parts']:
        fair['eff'] = None
    base = fair['eff'] or cur_price
    fair['fair_price_disp'] = _round_display(fair['fair_price'])
    fair['fair_offer'] = _fair_offer(fair['fair_price_disp'], fair['eff'], cur_price) if fair['eff'] else None
    ref = fair['fair_offer'] or fair['fair_price_disp']
    fair['delta_pct'] = round((cur_price / ref - 1) * 100) if cur_price and ref else None
    # Kaltmiete (as stated, or estimated for warm-basis ads) and the fair Kaltmiete: the fair
    # normalised Warmmiete minus everything added on top of the Kaltmiete to normalise it
    rb = ml.rent_breakdown(cur_price, fair.get('cost'), fair['features'], fair['metrics'].get('cost_assumptions'),
                           ml.cost_models_for(fair['model_id'])) if fair['eff'] else None
    fair['kalt'], fair['kalt_est'] = (round(rb['kalt']), rb['kalt_est']) if rb else (None, False)
    fair['fair_kalt'] = _fair_offer(fair['fair_price_disp'], fair['eff'], fair['kalt']) if fair['kalt'] else None
    fair['bars'] = _rent_bars(rb, fair['fair_price_disp'], fair['features'].get('wohnflaeche')) if rb else None
    m = fair['metrics']
    fair['mae'] = ((m.get('by_offer') or {}).get(fair.get('offer')) or m['candidates'][m['chosen']])['mae']
    fair['median_ape'] = round(m['candidates'][m['chosen']]['median_ape'] * 100)
    feats = {f['key']: f for f in fair['definition']['features']}
    def show(f, v):
        if v is None:
            return 'unbekannt'
        if f['type'] == 'bool':
            return 'Ja' if v else 'Nein'
        return int(v) if isinstance(v, float) and v.is_integer() else v
    pred = next((x for x in db.get_listing_predictions(listing_id) if x['feature_set_id'] == fair['fs_id']), None)
    # effect of each value on the fair price, cached by ml.refresh_predictions (fractions of the model's value)
    stored = ((pred or {}).get('data') or {}).get('impacts')
    # features missing from the stored dict have (almost) no effect -> 0; None only if nothing was stored
    imp = {f['key']: (stored.get(f['key'], 0.0) * fair['fair_price']) for f in fair['definition']['features']
           if f['key'] != 'wohnflaeche'} if stored else {}      # Wohnfläche: no figure (deviation from the mean is misleading)
    excl_keys = set(fair['definition'].get('exclude') or []) if fair['definition'].get('unified') else set()
    # exclusion flags (Tausch, WG, Nießbrauch) are not model inputs: no impact figure; set ones explain why there is no rating
    fair['excluded'] = [feats[k]['label'] for k in excl_keys if fair['features'].get(k) and k in feats]
    fair['facts'] = [(f['label'], show(f, fair['features'].get(f['key'])),
                      None if f['key'] in excl_keys else imp.get(f['key']))
                     for f in fair['definition']['features']]
    cost = fair.get('cost')
    if cost is not None:          # extracted cost data that the model also predicts
        heat = cost.get('heat') or {}
        fair['facts'] += [('Energieträger', CARRIER_LABELS.get(heat.get('carrier'), 'unbekannt'), None),
                          ('Energiebedarf (kWh/m²·a)', _num(heat.get('kwh')) if heat.get('kwh') else 'unbekannt', None)]
    fair['predicted'] = _predicted_facts(listing_id, fair)
    return fair


CARRIER_LABELS = {'gas': 'Gas', 'oel': 'Heizöl', 'fernwaerme': 'Fernwärme', 'strom': 'Strom (Direktheizung)',
                  'waermepumpe': 'Wärmepumpe', 'pellets': 'Holzpellets', 'holz': 'Scheitholz'}
HEAT_SRC_LABELS = {'ml': 'GB-Modell (mit Energieklasse)', 'ml_baujahr': 'GB-Modell (Baujahr/Sanierung/Energieträger)',
                   'energieklasse': 'Richtwert der Energieklasse', 'pauschal': 'pauschal (keine Daten)'}


def _num(v, dec=0):
    s = f'{v:,.{dec}f}'.replace(',', ' ').replace('.', ',').replace(' ', '.')
    return s


def _predicted_facts(listing_id, fair):
    """Stored results of the active model (listing_predictions) as [(label, value, note)]."""
    p = next((x for x in db.get_listing_predictions(listing_id) if x['feature_set_id'] == fair['fs_id']), None)
    if not p:
        return None
    d, rent = p['data'], fair.get('cost') is not None
    out = [('Angemessene normierte Warmmiete' if rent else 'Angemessener Preis', _num(d['fair_price']) + ' €',
            'Modellwert ohne Offset' if fair.get('offset') else '')]
    if 'fair_kauf' in d:      # unified model: two outputs (rent, sale), each trained only on listings of that offer
        out = [('Angemessene normierte Warmmiete', _num(d['fair_miete']) + ' €/Monat',
                'Modellausgang Miete' + (' · ohne Offset' if fair.get('offset') else '')),
               ('Angemessener Kaufpreis', _num(d['fair_kauf']) + ' €',
                'Modellausgang Kauf' + (' · ohne Offset' if fair.get('offset') else ''))]
    if 'heat_kwh_m2' in d:
        used = d.get('heat_used') != 'anzeige'
        out.append(('Energiebedarf (kWh/m²·a)', _num(d['heat_kwh_m2']),
                    HEAT_SRC_LABELS.get(d['heat_kwh_src'], d['heat_kwh_src'])
                    + (' · verwendet' if used else ' · nicht verwendet, Anzeigewert vorhanden')))
        c = fair['cost']
        nk_used = c.get('basis') != 'kalt' or c.get('add') is None
        heat_used = nk_used or 'heizung' in (c.get('extra') or [])
        out.append(('Heizkosten (€/Monat)', _num(d['heat_eur']) + ' €',
                    f"{'Anzeigewert' if not used else 'Prognose'} × {_num(d['heat_eur_kwh'], 3)} €/kWh "
                    f"({CARRIER_LABELS.get(d.get('heat_carrier'), 'Energieträger unbekannt')})"
                    + ('' if heat_used else ' · nicht verwendet, in Nebenkosten lt. Anzeige enthalten')))
        out.append(('Betriebskosten ohne Heizung (€/Monat)', _num(d['nk_eur']) + ' €',
                    ('GB-Modell' if d['nk_src'] == 'ml' else 'pauschal 2 €/m²')
                    + (' · verwendet' if nk_used else ' · nicht verwendet, Nebenkosten lt. Anzeige')))
    return {'rows': out, 'model_id': p['model_id'], 'predicted_at': p['predicted_at']}


@app.route('/listing/<int:listing_id>/archive')
def listing_archive(listing_id):
    """Wayback-style view: newest archived version by default, timeline of all versions."""
    listing = db.get_listing(listing_id)
    if not listing:
        abort(404)
    versions = sorted(db.get_versions(listing_id), key=lambda v: v['version'])
    versions = [v for v in versions if v['has_html']] or versions   # snapshots = stored pages
    if not versions:
        abort(404)
    want = request.args.get('v', type=int)
    idx = next((i for i, v in enumerate(versions) if v['version'] == want), len(versions) - 1)
    cur = versions[idx]
    prev = versions[idx - 1] if idx > 0 else None
    prices = db.get_price_history(listing_id)

    def price_at(i):    # price valid at version i = last observation before the next version
        end = versions[i + 1]['fetched_at'] if i + 1 < len(versions) else '9999'
        seen = [p['price_text'] for p in prices if p['observed_at'] < end]
        return seen[-1] if seen else None

    src = sources.get(listing['source'])

    def image_urls(v):    # {full-size URL: [stored variants]} – one entry per photo
        urls = db.get_version_images(listing_id, v['version']) or (
            [v['image_url']] if v['image_url'] else [])
        photos = {}
        for u in urls:
            photos.setdefault(src.full_image_url(u), []).append(u)
        return photos

    def img(full, variants):    # prefer the archived full-size file, else any archived variant
        name = next(filter(None, (archive.local_name(u) for u in [full, *variants])), None)
        return {'url': full, 'src': ('/archive/img/' + name) if name else full}

    price = price_at(idx)
    cur_imgs = image_urls(cur)
    prev_imgs = image_urls(prev) if prev else {}
    images = [dict(img(u, vs), new=bool(prev) and u not in prev_imgs) for u, vs in cur_imgs.items()]
    removed_images = [img(u, vs) for u, vs in prev_imgs.items() if u not in cur_imgs] if prev else []
    diff = None
    if prev:
        diff = {k: _wdiff(o, n) for k, o, n in (
            ('title', prev['title'], cur['title']),
            ('location', prev['location'], cur['location']),
            ('description', prev['description'], cur['description']),
            ('price', price_at(idx - 1), price))}
        diff = {k: {'segs': v, 'changed': any(op != 'eq' for op, _ in v)} for k, v in diff.items()}
        diff['images'] = {'changed': bool(removed_images or any(i['new'] for i in images))}
    fair = _fair_info(listing_id, prices)
    source_names = {s.name: s.display_name for s in sources.all_sources()}
    raw = db.get_version_html(listing_id, cur['version']) if cur['has_html'] else None
    has_page = bool(raw) and not raw.lstrip().startswith('{')   # ImmoScout archives JSON, not a page
    view = request.args.get('view')
    if view not in ('page', 'data') or (view == 'page' and not has_page):
        view = 'page' if has_page else 'data'
    return render_template('archive.html', price_hist=[{'t': p['observed_at'], 'price': p['price'], 'label': p['price_text']} for p in prices], listing=listing, versions=versions, cur=cur, prev=prev,
                           idx=idx, images=images, removed_images=removed_images, diff=diff,
                           price=price, has_page=has_page, view=view, fair=fair,
                           source_name=source_names.get(listing['source'], listing['source']))


def _wdiff(old, new):
    """Word-level diff as [(op, text)], op in eq/ins/del."""
    a, b = re.findall(r'\s+|\S+', old or ''), re.findall(r'\s+|\S+', new or '')
    segs = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == 'equal':
            segs.append(('eq', ''.join(a[i1:i2])))
            continue
        if i2 > i1:
            segs.append(('del', ''.join(a[i1:i2])))
        if j2 > j1:
            segs.append(('ins', ''.join(b[j1:j2])))
    return segs


@app.route('/listing/<int:listing_id>/version/<int:version>/page')
def listing_version_page(listing_id, version):
    """The archived original page, as it was fetched, for the archive iframe. Scripts
    are stripped and the response is sandboxed; stylesheets, fonts and images come from
    our own asset archive (state at archive time), not from the origin."""
    raw = db.get_version_html(listing_id, version)
    listing = db.get_listing(listing_id)
    if raw is None or not listing:
        abort(404)
    soup = BeautifulSoup(raw, 'lxml')
    mapping = db.get_version_assets(listing_id, version)
    root = '//' + request.host + '/'    # scheme-relative: behind a proxy host_url may say http

    src = sources.get(listing['source'])

    def local(u):    # archived copy of this asset (as of this version), else the ad photo from the image archive
        if u in mapping and pagearchive.has_asset(mapping[u]):
            return root + 'archive/asset/' + mapping[u]
        if name := archive.picture_name(src, u):
            return root + 'archive/img/' + name
        if u in mapping:
            return root + 'archive/asset/' + mapping[u]
        return None
    pagearchive.walk_page(soup, listing['url'], local)
    for t in soup.find_all(['script', 'iframe', 'object', 'embed']):
        t.decompose()
    for t in soup.find_all('meta', attrs={'http-equiv': re.compile('refresh', re.I)}):
        t.decompose()
    for t in soup.find_all(True):
        for a in [a for a in t.attrs if a.lower().startswith('on')]:
            del t.attrs[a]
    head = soup.head or soup.new_tag('head')
    if soup.head is None and soup.html is not None:
        soup.html.insert(0, head)
    base = soup.new_tag('base', href=listing['url'], target='_blank')
    head.insert(0, base)
    return Response(str(soup), mimetype='text/html', headers={
        'Content-Security-Policy': "sandbox allow-popups allow-popups-to-escape-sandbox; "
                                   "script-src 'none'; object-src 'none'",
        'X-Content-Type-Options': 'nosniff'})


@app.route('/listing/<int:listing_id>/version/<int:version>/html')
def listing_version_html(listing_id, version):
    html = db.get_version_html(listing_id, version)
    if html is None:
        abort(404)
    # Archived third-party page: serve as inert text/plain-sandboxed document.
    mime = 'application/json' if html.lstrip().startswith('{') else 'text/html'  # ImmoScout archives raw JSON
    return Response(html, mimetype=mime,
                    headers={'Content-Security-Policy': 'sandbox; script-src \'none\'',
                             'X-Content-Type-Options': 'nosniff'})


def _safe_next() -> str | None:
    """Same-site path from the form's `next` field (never an external URL)."""
    n = request.form.get('next') or ''
    return n if n.startswith('/') and not n.startswith('//') else None


@app.route('/listing/<int:listing_id>/hide', methods=['POST'])
@login_required
@csrf_protect
def hide_listing(listing_id):
    db.set_listing_hidden(listing_id, True)
    return redirect(_safe_next() or url_for('index'))


@app.route('/listing/<int:listing_id>/unhide', methods=['POST'])
@login_required
@csrf_protect
def unhide_listing(listing_id):
    db.set_listing_hidden(listing_id, False)
    return redirect(_safe_next() or url_for('index'))


# ── add / manage trackers ───────────────────────────────────────────────────────

def _inspect_url(url: str) -> dict:
    """Recognise a pasted URL and (for searches) count how many ads it would
    track / (for listings) fetch a quick summary. Returns a JSON-able dict."""
    url = url.strip()
    if not url:
        return {'ok': False, 'error': 'Bitte eine URL einfügen.'}
    source = sources.source_for_url(url)
    if source is None:
        known = ', '.join(s.display_name for s in sources.all_sources())
        return {'ok': False, 'error': f'URL nicht erkannt. Unterstützte Seiten: {known}.'}
    info = source.classify(url)
    if info is None:
        return {'ok': False, 'error': f'URL als {source.display_name}-Seite erkannt, '
                                      f'aber weder Anzeige noch Suche.'}
    if not info.supported:
        return {'ok': False, 'source': source.name, 'source_name': source.display_name,
                'type': info.type, 'error': info.note}

    base = {'ok': True, 'source': source.name, 'source_name': source.display_name,
            'type': info.type, 'label': info.label}
    if info.type == 'listing':
        try:
            scraped = source.fetch_listing(url)
        except (RateLimited, FetchFailed):
            scraped = None
        if scraped is None:
            return {'ok': False, 'error': 'Anzeige nicht abrufbar (entfernt oder gesperrt).'}
        base['label'] = scraped.title or info.label
        base['count'] = 1
        base['summary'] = (f'Einzelanzeige · {scraped.title or "?"} · '
                           f'{scraped.price_text or "—"}')
    else:
        count, label = source.describe_search(url)
        if label:
            base['label'] = label
        base['count'] = count
        n = f'~{count}' if count is not None else 'mehrere'
        base['summary'] = f'Suche · {base["label"]} · {n} Anzeigen'
    return base


@app.route('/inspect')
@login_required
def inspect():
    return jsonify(_inspect_url(request.args.get('url', '')))


@app.route('/add', methods=['POST'])
@login_required
@csrf_protect
def add_tracker():
    url = request.form.get('url', '').strip()
    label_in = request.form.get('label', '').strip()
    source = sources.source_for_url(url)
    if source is None:
        flash('URL nicht erkannt — keine unterstützte Quelle.', 'error')
        return redirect(url_for('index'))
    info = source.classify(url)
    if info is None or not info.supported:
        flash(info.note if info else 'URL-Typ nicht erkannt.', 'error')
        return redirect(url_for('index'))

    if info.type == 'listing':
        existing = db.find_listing_tracker(source.name, info.ad_id, url)
    else:
        existing = db.find_search_tracker(source.name, url)
    if existing:
        flash(f'Wird bereits getrackt: {existing["label"]}.', 'error')
        return redirect(url_for('index'))

    label = label_in or info.label or source.display_name
    tracker_id = db.add_tracker(source.name, info.type, label, url)
    _start_refresh([db.get_tracker(tracker_id)], force=True)
    return redirect(url_for('index'))


@app.route('/tracker/<int:tracker_id>/delete', methods=['POST'])
@login_required
@csrf_protect
def delete_tracker(tracker_id):
    db.delete_tracker(tracker_id)
    return redirect(url_for('index'))


@app.route('/tracker/<int:tracker_id>/pause', methods=['POST'])
@login_required
@csrf_protect
def pause_tracker(tracker_id):
    """Toggle `enabled`: paused trackers are not polled and sit collapsed at the page bottom."""
    t = db.get_tracker(tracker_id)
    if t is None:
        abort(404)
    db.set_tracker_enabled(tracker_id, not t['enabled'])
    return redirect(url_for('index'))


@app.route('/groups/create', methods=['POST'])
@login_required
@csrf_protect
def create_group():
    ids = [int(i) for i in request.form.getlist('ids') if i.isdigit()]
    gid = db.create_group(request.form.get('label', ''), ids)
    if gid is None:
        flash('Zum Zusammenlegen mindestens zwei Tracker auswählen.', 'error')
        return redirect(url_for('index'))
    return redirect(url_for('index', tracker_id=gid))


@app.route('/tracker/<int:tracker_id>/ungroup', methods=['POST'])
@login_required
@csrf_protect
def ungroup_tracker(tracker_id):
    db.set_tracker_group(tracker_id, None)
    return redirect(url_for('index'))


@app.route('/trackers/reorder', methods=['POST'])
@login_required
@csrf_protect
def reorder_trackers():
    data = request.get_json(silent=True) or {}
    ids = data.get('ids')
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids) or not ids:
        abort(400)
    db.reorder_trackers(ids)
    return jsonify({'status': 'ok'})


@app.route('/tracker/<int:tracker_id>/refresh', methods=['POST'])
@login_required
@csrf_protect
def refresh_tracker(tracker_id):
    tracker = db.get_tracker(tracker_id)
    if not tracker:
        return jsonify({'status': 'not found'}), 404
    todo = [t for t in db.get_trackers(enabled_only=True) if t.get('parent_id') == tracker_id] \
        if tracker['type'] == 'group' else [tracker]
    if not _start_refresh(todo):
        return jsonify({'status': 'busy', 'running': list(_active_refreshes)}), 409
    return jsonify({'status': 'started'}), 202


@app.route('/refresh_all', methods=['POST'])
@login_required
@csrf_protect
def refresh_all():
    if not _start_refresh(db.get_trackers(enabled_only=True)):
        flash('Es läuft bereits ein Poll — bitte warten, bis er fertig ist.', 'error')
    return redirect(url_for('index'))


# ── settings ───────────────────────────────────────────────────────────────────

SETTINGS_PAGES = [('fair_pricing', 'Angemessener-Preis-Modell')]
_trainings: dict[int, dict] = {}      # feature_set_id -> {status: running|done|error, msg}


@app.route('/settings')
@login_required
def settings_index():
    return redirect(url_for('settings_fair_pricing'))


def _fair_stats(fs: dict, fair_map: dict) -> dict:
    """How the asking prices of the feature set's listings relate to the *raw* ML prediction
    (median price / prediction - 1, in %) — the number to look at when choosing an offset."""
    ratios = []
    m0 = fs['models'][0]['metrics'] if fs['models'] else {}
    for r in db.get_training_rows(fs['id']):
        f = fair_map.get(r['listing_id'])
        if f and r['price'] and ml.is_plausible(r['price'], r['features'], m0.get('per'), f.get('per_range')):
            ratios.append(ml.effective_price(r['price'], r.get('cost'), r['features'], f.get('assume'),
                                             ml.cost_models_for(f.get('model_id'))) / f['raw'])
    if not ratios:
        return {}
    return {'n': len(ratios), 'median_pct': round((statistics.median(ratios) - 1) * 100, 1)}


@app.route('/settings/fair-pricing')
@login_required
def settings_fair_pricing():
    sets = db.get_feature_sets_overview()
    fair_map = db.get_fair_price_map()
    for fs in sets:
        fs['train'] = _trainings.get(fs['id'])
        fs['stats'] = _fair_stats(fs, fair_map)
        fs['has_costs'] = any(r.get('cost') for r in db.get_training_rows(fs['id']))
        fs['costs'] = db.get_cost_assumptions(fs['id'])
        act = next((m for m in fs['models'] if m['id'] == fs['active_model_id']), None)
        fs['cost_models'] = (act['metrics'].get('cost_models') if act else None) or {}
        for m in fs['models']:
            c = m['metrics']['candidates'][m['metrics']['chosen']]
            m['mae'] = round(c['mae']) if c.get('mae') is not None else None      # None: unified model, see by_offer
            m['median_ape'], m['r2'] = round(c['median_ape'] * 100, 1), c['r2']
            m['ratio'] = m['metrics'].get('ratio')
            m['by_offer'] = m['metrics'].get('by_offer') or {}
    counts = db.get_tracker_listing_counts()
    with_fs = {fs['tracker_id'] for fs in sets}
    without = [dict(t, listing_count=counts.get(t['id'], 0)) for t in db.get_trackers(groups=False)
               if t['id'] not in with_fs]
    pidx = {'window': priceindex.window_days(), 'base': priceindex.base_day(), 'default_window': priceindex.DEFAULT_WINDOW}
    return render_template('settings_fair_pricing.html', sets=sets, without=without, cost_fields=COST_FIELDS,
                           pidx=pidx, pages=SETTINGS_PAGES, page='fair_pricing')


@app.route('/settings/fair-pricing/status')
@login_required
def settings_fair_pricing_status():
    return jsonify({str(k): v for k, v in _trainings.items()})


@app.route('/settings/fair-pricing/<int:fs_id>/train', methods=['POST'])
@login_required
@csrf_protect
def settings_train_model(fs_id):
    fs = db.get_feature_set_by_id(fs_id)
    if not fs:
        abort(404)
    if _trainings.get(fs_id, {}).get('status') == 'running':
        flash('Training läuft bereits.', 'error')
        return redirect(url_for('settings_fair_pricing'))
    activate = request.form.get('activate') == '1'
    _trainings[fs_id] = {'status': 'running', 'msg': '', 'started': datetime.utcnow().isoformat(timespec='seconds')}

    def _run():
        try:
            metrics = ml.train(fs['name'], activate=activate)
            c = metrics['candidates'][metrics['chosen']]
            _trainings[fs_id] = {'status': 'done', 'msg': f"Modell {metrics['model_id']} ({metrics['chosen'].replace('_', ' ')}, "
                                 f"Ø-Fehler {c['mae']:.0f} €) trainiert" + (' und aktiviert.' if activate else '.')}
        except BaseException as e:          # ml.train signals "too few listings" via SystemExit
            logger.exception('Training of feature set %s failed', fs['name'])
            _trainings[fs_id] = {'status': 'error', 'msg': str(e) or e.__class__.__name__}

    threading.Thread(target=_run, daemon=True).start()
    return redirect(url_for('settings_fair_pricing'))


@app.route('/settings/fair-pricing/<int:fs_id>/model', methods=['POST'])
@login_required
@csrf_protect
def settings_select_model(fs_id):
    fs = db.get_feature_set_by_id(fs_id)
    try:
        model_id = int(request.form.get('model_id', ''))
    except ValueError:
        abort(400)
    if not fs or not db.set_active_model(fs_id, model_id):
        abort(404)
    try:        # listings added since that model was trained still need a prediction from it
        ml.predict(fs['name'], model_id=model_id)
    except SystemExit as e:
        flash(str(e), 'error')
    ml.refresh_predictions(fs_id)       # stored results now come from the newly chosen model
    flash(f'Modell {model_id} wird jetzt für den angemessenen Preis verwendet.', 'ok')
    return redirect(url_for('settings_fair_pricing'))


@app.route('/settings/fair-pricing/<int:fs_id>/model/delete', methods=['POST'])
@login_required
@csrf_protect
def settings_delete_model(fs_id):
    try:
        model_id = int(request.form.get('model_id', ''))
    except ValueError:
        abort(400)
    if not db.get_feature_set_by_id(fs_id) or not db.delete_model(fs_id, model_id):
        abort(404)
    ml.refresh_predictions(fs_id)       # the active model may have changed
    flash(f'Modell {model_id} gelöscht.', 'ok')
    return redirect(url_for('settings_fair_pricing'))


COST_FIELDS = [('strom_kwh', 'Strom (€/kWh)'), ('strom_verbrauch', 'Stromverbrauch (kWh/Jahr)'),
               ('gas_kwh', 'Erdgas (€/kWh)'), ('oel_l', 'Heizöl (€/Liter)'), ('fernwaerme_kwh', 'Fernwärme (€/kWh)'),
               ('pellets_kg', 'Holzpellets (€/kg)'), ('holz_rm', 'Scheitholz (€/Raummeter)'),
               ('internet', 'Internet (€/Monat)'), ('stellplatz', 'PKW-Stellplatz (€/Monat)'),
               ('wasser', 'Wasser (€/Monat)'), ('muell', 'Müllabfuhr (€/Monat)')]


@app.route('/settings/fair-pricing/<int:fs_id>/costs', methods=['POST'])
@login_required
@csrf_protect
def settings_set_costs(fs_id):
    if not db.get_feature_set_by_id(fs_id):
        abort(404)
    vals = {}
    for key, _ in COST_FIELDS:
        try:
            v = float(request.form.get(key, '').strip().replace(',', '.'))
        except ValueError:
            v = math.nan
        if not math.isfinite(v) or not 0 <= v <= 100000:
            flash('Alle Kostenannahmen müssen Zahlen zwischen 0 und 100000 sein.', 'error')
            return redirect(url_for('settings_fair_pricing'))
        vals[key] = round(v, 2)
    db.set_cost_assumptions(fs_id, vals)
    flash('Kostenannahmen gespeichert – sie gelten ab dem nächsten Training.', 'ok')
    return redirect(url_for('settings_fair_pricing'))


@app.route('/settings/fair-pricing/<int:fs_id>/offset', methods=['POST'])
@login_required
@csrf_protect
def settings_set_offset(fs_id):
    if not db.get_feature_set_by_id(fs_id):
        abort(404)
    raw = request.form.get('offset', '').strip().replace(',', '.').replace('%', '')
    try:
        pct = float(raw or 0)
    except ValueError:
        pct = math.nan
    if not math.isfinite(pct) or not -90 <= pct <= 200:
        flash('Offset muss eine Zahl zwischen -90 und 200 (%) sein.', 'error')
    else:
        db.set_fair_offset(fs_id, round(pct, 2))
        flash(f'Offset {pct:+g} % gespeichert.', 'ok')
    return redirect(url_for('settings_fair_pricing'))


@app.route('/settings/price-index', methods=['POST'])
@login_required
@csrf_protect
def settings_price_index():
    """Window (days a listing counts as new) and base day (= 100) of the price index. A changed window
    rewrites the whole stored index; the base day only rescales at read time."""
    try:
        window = int(request.form.get('window', '').strip())
    except ValueError:
        window = 0
    base = request.form.get('base', '').strip()
    try:
        if base:
            date.fromisoformat(base)
    except ValueError:
        base = None
    if not 1 <= window <= 90 or base is None:
        flash('Fenster muss 1–90 Tage sein, Basistag ein Datum (JJJJ-MM-TT) oder leer.', 'error')
        return redirect(url_for('settings_fair_pricing'))
    changed = window != priceindex.window_days()
    db.set_setting('price_index_window', str(window))
    db.set_setting('price_index_base', base)
    if changed:
        priceindex.recompute()
    flash(f'Preisindex: Fenster {window} Tage, Basis {base or "keine (Rohwert)"}.', 'ok')
    return redirect(url_for('settings_fair_pricing'))


@app.route('/refresh_status')
def refresh_status():
    return jsonify({'running': list(_active_refreshes)})


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=False)
