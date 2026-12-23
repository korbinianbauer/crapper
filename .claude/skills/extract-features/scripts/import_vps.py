"""Runs ON THE VPS (cwd /var/www/crapper): venv/bin/python - < import_vps.py with merged.json at the path in argv[1].
Never overwrites existing features. ml.predict also refreshes predictions and corrects the price index retroactively."""
import json, sys
sys.path.insert(0, '.')
import db, ml
NAME = 'immobilie_v1'
fs = db.get_feature_set(NAME)['id']
rows = {int(k): v for k, v in json.load(open(sys.argv[1])).items()}
with db.get_db() as con:
    have = {r[0] for r in con.execute('SELECT listing_id FROM listing_features WHERE feature_set_id = ?', (fs,))}
new = {k: v for k, v in rows.items() if k not in have}
print('saved', db.save_listing_features(fs, new), '| already there', len(rows) - len(new))
print('predicted', ml.predict(NAME, list(new)) if new else 0)
with db.get_db() as con:
    mid = db.active_model_id(fs)
    print('active model', mid, '| features without prediction (excl. _skip):', con.execute(
        """SELECT COUNT(*) FROM listing_features lf WHERE feature_set_id = ? AND COALESCE(json_extract(data, '$._skip'), 0) = 0
           AND listing_id NOT IN (SELECT listing_id FROM fair_prices WHERE model_id = ?)""", (fs, mid)).fetchone()[0])
    print('price index, last day per tracker (tracker, day, index, n, computed):')
    for r in con.execute('SELECT tracker_id, MAX(day), idx, n, computed_at FROM price_index GROUP BY tracker_id'): print(tuple(r))
