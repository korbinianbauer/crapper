"""python3 validate.py <workdir>: checks out/*.json (types, ranges, complete ids), unifies the distances per PLZ,
applies fixes.json ({"<id>": {field: value}}, "_skip": false removes the flag) and writes merged.json."""
import glob, json, os, re, sys
w = sys.argv[1]
e = json.load(open(f'{w}/export.json'))
FEAT = {f['key']: f['type'] for f in e['features']}
ads = {x['id']: x for x in e['ads']}
fixes = json.load(open(f'{w}/fixes.json')) if os.path.exists(f'{w}/fixes.json') else {}
CARRIERS = {'gas', 'oel', 'fernwaerme', 'strom', 'waermepumpe', 'pellets', 'holz'}
RANGE = {'energieklasse': (0, 8), 'ausstattung': (0, 3), 'zustand': (0, 4), 'einkommensstufe': (1, 5),
         'plz': (1000, 99999), 'baujahr': (1200, 2035)}
merged, problems, missing = {}, [], []


def num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


for fn in sorted(glob.glob(f'{w}/in/b*.txt')):
    b = os.path.basename(fn)[:-4]
    ids = {int(m) for m in re.findall(r'^===== ANZEIGE id=(\d+)', open(fn).read(), re.M)}
    try:
        data = {int(k): v for k, v in json.load(open(f'{w}/out/{b}.json')).items()}
    except FileNotFoundError:
        missing.append(b); continue
    except (ValueError, AttributeError) as x:
        problems.append(f'{b}: invalid JSON ({x})'); continue
    if ids - set(data): problems.append(f'{b}: ids missing {sorted(ids - set(data))}')
    if set(data) - ids: problems.append(f'{b}: foreign ids {sorted(set(data) - ids)}')
    for lid in ids & set(data):
        r, x, o = {**data[lid], **fixes.get(str(lid), {})}, ads[lid], {}
        for f in FEAT:
            if f not in r: problems.append(f'{b}/{lid}: key {f} missing')
        for f in set(r) - set(FEAT):
            if not f.startswith('_'): problems.append(f'{b}/{lid}: unknown key {f}')
        for f, t in FEAT.items():
            v = r.get(f)
            bad = v is not None and (num(v) is None if t == 'num' else not isinstance(v, bool if t == 'bool' else str))
            if f in RANGE and not bad and v is not None and not RANGE[f][0] <= v <= RANGE[f][1]: bad = True
            if bad: problems.append(f'{b}/{lid}: {f}={v!r} dropped'); v = None
            o[f] = bool(v) if t == 'bool' else v
        if x['art'] == 'wohnung': o['grundstueck'] = None
        for k, d in zip(('dist_muenchen', 'dist_tegernsee', 'dist_schliersee'), e['plz_dist'].get(str(o['plz']), ())):
            if d is not None: o[k] = d
        o['_angebot'], o['_todo'] = x['angebot'], []
        if r.get('_skip'): o['_skip'] = True
        if x['angebot'] == 'miete':
            c = r.get('_cost') or {}; h = c.get('heat') or {}
            if c.get('basis') not in ('kalt', 'warm'): problems.append(f'{b}/{lid}: _cost.basis missing -> kalt')
            o['_cost'] = {'basis': c.get('basis') if c.get('basis') in ('kalt', 'warm') else 'kalt', 'add': num(c.get('add')),
                          'incl': [i for i in c.get('incl') or [] if i in ('strom', 'internet', 'stellplatz')],
                          'extra': [i for i in c.get('extra') or [] if i in ('heizung', 'wasser', 'muell')],
                          'sp': num(c.get('sp')),
                          'heat': {'carrier': h.get('carrier') if h.get('carrier') in CARRIERS else None, 'kwh': num(h.get('kwh'))}}
            if 'stellplatz' in o['_cost']['incl'] and o['_cost']['sp']:
                problems.append(f'{b}/{lid}: parking both in incl and sp')
        if not o['wohnflaeche'] and not o.get('_skip'): problems.append(f'{b}/{lid}: no wohnflaeche')
        merged[lid] = o
json.dump(merged, open(f'{w}/merged.json', 'w'), ensure_ascii=False)
print(f'{len(merged)} of {len(ads)} listings valid; batches without output: {missing or "none"}; {len(problems)} problems')
print('\n'.join(problems[:80]))
print('\n_skip:')
for lid, o in merged.items():
    if o.get('_skip'): print(' ', lid, ads[lid]['angebot'], ads[lid]['preis'], '|', ads[lid]['title'][:90])
print('\ngewerblich=true by source:', {s: f"{sum(o['gewerblich'] for i, o in merged.items() if ads[i]['source'] == s)}"
      f"/{sum(ads[i]['source'] == s for i in merged)}" for s in ('kleinanzeigen', 'immoscout')})
