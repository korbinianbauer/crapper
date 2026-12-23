"""Hedonic price index of NEW listings (fair-price model) — computed per tracker and stored per day.

Per day D: geometric mean of (normalised initial asking price / model fair price) over the listings that
first appeared in the `window` days up to D (`price_index_window`, default 7). Only fresh listings count:
the stock that stays online for long is systematically overpriced (cheap flats are let quickly), so an
index over all listings alive drifts whenever its composition changes (e.g. after training, when the
stock the model was fitted on is replaced by new listings). Listings already there at a tracker's first
poll are never "new" (their real start is unknown). Price cuts of a listing later on do not count —
the index measures the asking prices of new offers.

The stored values are raw (level = new listings vs. the model); the chart divides them by the value of
the base day (`price_index_base`, ISO date — that day = 100). The values are persisted in `price_index` so that
* the daily poll appends today's value when it is finished (`update_daily`, called by
  `poller.poll_all_due`) — listings that have no features/prediction yet are missing from it;
* once those are extracted and predicted (or the model changes), the history is corrected
  retroactively with `recompute(since=…)` — called by `ml.predict` / `ml.refresh_predictions`, or by hand:
  `python priceindex.py recompute [tracker_id] [--since YYYY-MM-DD]`, `python priceindex.py update`.
"""
import logging
import math
import sys
from datetime import date, datetime, timedelta

import db
import ml

logger = logging.getLogger(__name__)

MIN_INDEX_N = 5             # fewer new listings in the window → no index value
DEFAULT_WINDOW = 7          # days
_IDX_CACHE: dict = {}


def window_days() -> int:
    try:
        return max(1, min(90, int(db.get_setting('price_index_window', str(DEFAULT_WINDOW)))))
    except ValueError:
        return DEFAULT_WINDOW


def base_day() -> str:
    """ISO date whose index value is shown as 100 ('' = no rescaling)."""
    return db.get_setting('price_index_base', '')


def rebase(idx: dict, base: str | None = None) -> dict:
    """{day: raw index} → divided by the value on the base day (or the first day with a value after it;
    if there is none, the last value before it). Unchanged if no base is set."""
    base = base_day() if base is None else base
    vals = sorted((d, v) for d, v in idx.items() if v)
    if not base or not vals:
        return idx
    ref = next((v for d, v in vals if d >= base), vals[-1][1])
    return {d: (v / ref if v else v) for d, v in idx.items()}


def listing_ratio(card: dict, fair: dict | None):
    """(first day, ratio, model trained_at) of one listing: its first plausible asking price, normalised
    (rents incl. Nebenkosten/Heizung …, `ml.effective_price`), divided by the raw model prediction.
    None if it has no prediction or no plausible price."""
    if not fair or not fair.get('raw') or not card['history']:
        return None
    key = (card['id'], fair.get('model_id'), len(card['history']))
    if key not in _IDX_CACHE:
        cm, r = ml.cost_models_for(fair.get('model_id')), None
        for h in card['history']:
            p = h['price']
            if p is not None and ml.is_plausible(p, fair['features'], fair['per'], fair.get('per_range')):
                v = ml.effective_price(p, fair.get('cost'), fair['features'], fair.get('assume'), cm) or p
                r = v / fair['raw']
                break
        _IDX_CACHE[key] = r
    r = _IDX_CACHE[key]
    if not r:
        return None
    return date.fromisoformat(card['history'][0]['t'][:10]), r, fair.get('trained_at')


def index_by_day(items: list[dict], fair_map: dict, today: date | None = None, window: int | None = None):
    """({day iso: (raw index | None, n)}, trained dates) for the listings `items` (cards with `id`,
    `history` and `stock`: True = part of a tracker's initial stock, never counted as new)."""
    today = today or date.today()
    window = window or window_days()
    rows = []
    for it in items:
        x = None if it.get('stock') else listing_ratio(it, fair_map.get(it['id']))
        if x:
            rows.append(x)
    trained = sorted({(t or '')[:10] for _, _, t in rows if t})
    if not rows:
        return {}, trained
    by_day: dict = {}
    for d, r, _ in rows:
        by_day.setdefault(d, []).append(math.log(r))
    first = min(by_day)
    out = {}
    for k in range((today - first).days + 1):
        day = first + timedelta(k)
        logs = [x for j in range(window) for x in by_day.get(day - timedelta(j), ())]
        out[day.isoformat()] = (math.exp(sum(logs) / len(logs)) if len(logs) >= MIN_INDEX_N else None, len(logs))
    return out, trained


INITIAL_POLL = timedelta(hours=12)   # memberships found this soon after a tracker's first find = its initial stock


def initial_stock() -> set[int]:
    """Listings that a tracker found in its first poll (within `INITIAL_POLL` of its earliest membership):
    they were online before, their real start is unknown."""
    with db.get_db() as conn:
        rows = conn.execute('SELECT tracker_id, listing_id, first_seen FROM tracker_listings').fetchall()
    start: dict = {}
    for tid, _, fs in rows:
        t = datetime.fromisoformat(fs)
        if tid not in start or t < start[tid]:
            start[tid] = t
    return {lid for tid, lid, fs in rows if datetime.fromisoformat(fs) < start[tid] + INITIAL_POLL}


def tracker_cards():
    """[(tracker_id, [cards])] for every tracker; a group also contains its members' listings.
    `stock` marks a listing of some tracker's initial stock (see `initial_stock`)."""
    trackers = db.get_trackers()
    memberships = db.get_tracker_memberships()
    hist = db.get_price_history_map()
    stock = initial_stock()
    cards = {l['id']: {'id': l['id'], 'active': bool(l['active']), 'last_seen': l['last_seen'], 'stock': l['id'] in stock,
                       'history': [{'t': h['observed_at'], 'price': h['price']} for h in hist.get(l['id'], [])]}
             for l in db.get_all_listings()}
    res = []
    for t in trackers:
        tids = [t['id']] + ([m['id'] for m in trackers if m.get('parent_id') == t['id']]
                            if t['type'] == 'group' else [])
        ids = list(dict.fromkeys(i for tid in tids for i in memberships.get(tid, []) if i in cards))
        res.append((t['id'], [cards[i] for i in ids]))
    return res


def recompute(tracker_id: int | None = None, since: str | None = None) -> int:
    """(Re)write the stored index of one tracker or all, for the days from `since` (ISO date; default:
    the whole history). Days before `since` stay as they are. Returns the number of rows written."""
    fair_map = db.get_fair_price_map()
    window = window_days()
    now, n = datetime.now().isoformat(timespec='seconds'), 0
    for tid, items in tracker_cards():
        if tracker_id is not None and tid != tracker_id:
            continue
        days, _ = index_by_day(items, fair_map, window=window)
        rows = [(tid, d, v, cnt, now) for d, (v, cnt) in days.items() if since is None or d >= since]
        db.save_price_index(tid, rows, since)
        n += len(rows)
    logger.info('Price index: %d day values (re)written', n)
    return n


def update_daily() -> int:
    """After a poll: append today's value (and re-write yesterday's, whose listings may have just
    changed) for every tracker."""
    return recompute(since=(date.today() - timedelta(days=1)).isoformat())


def safe_recompute(tracker_id=None, since=None):
    """For hooks: never let an index problem break the caller."""
    try:
        return recompute(tracker_id, since)
    except Exception as e:
        logger.error('Price index recompute failed: %s', e)
        return 0


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    db.init_db()
    a = sys.argv[1:]
    if not a or a[0] not in ('recompute', 'update'):
        sys.exit(__doc__)
    if a[0] == 'update':
        update_daily()
    else:
        since = a[a.index('--since') + 1] if '--since' in a else None
        tid = next((int(x) for x in a[1:] if x.isdigit()), None)
        recompute(tid, since)
