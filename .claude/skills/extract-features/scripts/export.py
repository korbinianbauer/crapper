"""Runs ON THE VPS (stdin of venv/bin/python, cwd /var/www/crapper); prints one JSON object:
ads without features in `immobilie_v1`, the feature definition and the per-PLZ distances already stored.
Only collects texts - features are read by agents, never extracted here."""
import collections, json, re, statistics, sys, zlib
sys.path.insert(0, '.')
import db
from bs4 import BeautifulSoup

NAME, MAX_TEXT = 'immobilie_v1', 12000


def provider(source, raw):
    """Provider block as text (needed to judge `gewerblich`)."""
    if not raw:
        return None
    raw = zlib.decompress(raw).decode('utf8', 'replace')
    if source == 'immoscout':
        j = json.loads(raw)
        a = next((s for s in j.get('sections', []) if s.get('type') == 'AGENTS_INFO'), {})
        priv = (j.get('adTargetingParameters') or {}).get('obj_privateOffer')
        return f"Firma: {a.get('company')} | Name: {a.get('name')} | obj_privateOffer={priv}"
    s = BeautifulSoup(raw, 'lxml')
    b = s.select_one('#viewad-profile-box') or s.select_one('#viewad-contact')
    return re.sub(r'\s+', ' ', b.get_text(' ')).strip()[:300] if b else None


with db.get_db() as con:
    fs_id, definition = con.execute('SELECT id, definition FROM feature_sets WHERE name = ?', (NAME,)).fetchone()
    # enabled real-estate searches, offer and kind from the URL (…wohnung-mieten…, …haus-kaufen…)
    trackers = {}
    for tid, url in con.execute("SELECT id, url FROM trackers WHERE enabled = 1 AND type = 'search'"):
        m = re.search(r'(wohnung|haus)-(mieten|kaufen)', url or '')
        if m:
            trackers[tid] = (m.group(1), {'mieten': 'miete', 'kaufen': 'kauf'}[m.group(2)])
    marks = ','.join(map(str, trackers))
    rows = con.execute(f'''SELECT l.id, l.source, l.active, MIN(tl.tracker_id) FROM listings l
        JOIN tracker_listings tl ON tl.listing_id = l.id WHERE tl.tracker_id IN ({marks})
        AND l.id NOT IN (SELECT listing_id FROM listing_features WHERE feature_set_id = ?)
        GROUP BY l.id ORDER BY l.active DESC, l.id DESC''', (fs_id,)).fetchall()
    ads, no_text = [], []
    for lid, source, active, tid in rows:
        v = con.execute('''SELECT title, location, description FROM listing_versions WHERE listing_id = ?
                           ORDER BY version DESC LIMIT 1''', (lid,)).fetchone()
        if not v or not v[2]:
            no_text.append([lid, active])
            continue
        raw = con.execute('''SELECT raw_html FROM listing_versions WHERE listing_id = ? AND raw_html IS NOT NULL
                             ORDER BY version DESC LIMIT 1''', (lid,)).fetchone()
        p = con.execute('''SELECT price_text, price FROM price_history WHERE listing_id = ?
                           ORDER BY observed_at DESC, id DESC LIMIT 1''', (lid,)).fetchone()
        art, offer = trackers[tid]
        ads.append({'id': lid, 'source': source, 'angebot': offer, 'art': art, 'title': v[0], 'location': v[1],
                    'preis': (p[0] or p[1]) if p else None, 'anbieter': provider(source, raw[0] if raw else None),
                    'text': v[2][:MAX_TEXT]})
    dist = collections.defaultdict(lambda: ([], [], []))
    for (x,) in con.execute('SELECT data FROM listing_features WHERE feature_set_id = ?', (fs_id,)):
        d = json.loads(x)
        for i, k in enumerate(('dist_muenchen', 'dist_tegernsee', 'dist_schliersee')):
            if d.get('plz') and d.get(k) is not None and not d.get('_skip'):
                dist[int(d['plz'])][i].append(d[k])
print(json.dumps({'ads': ads, 'no_text': no_text, 'features': json.loads(definition)['features'],
                  'plz_dist': {p: [round(statistics.median(v)) if v else None for v in t] for p, t in dist.items()}},
                 ensure_ascii=False))
