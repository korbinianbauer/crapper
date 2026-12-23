"""python3 split.py <workdir> [batch size=25]: export.json -> in/bNN.txt (one file per agent, limited by ads and characters)."""
import json, os, sys, textwrap
w, n = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 25
MAX_CHARS = 110_000
e = json.load(open(f'{w}/export.json'))
ads = e['ads']
os.makedirs(f'{w}/in', exist_ok=True); os.makedirs(f'{w}/out', exist_ok=True)


def wrap(t):
    return '\n'.join(x for line in t.split('\n') for x in (textwrap.wrap(line, 300) or ['']))


def render(x):
    return (f"===== ANZEIGE id={x['id']} | source={x['source']} | angebot={x['angebot']} | art={x['art']} =====\n"
            f"Titel: {x['title']}\nOrt: {x['location']}\nPreis: {x['preis']}\nAnbieter: {x['anbieter']}\n"
            f"--- Text ---\n{wrap(x['text'])}\n")


batches = [[]]
for t in map(render, ads):
    if batches[-1] and (len(batches[-1]) >= n or sum(map(len, batches[-1])) + len(t) > MAX_CHARS):
        batches.append([])
    batches[-1].append(t)
for i, b in enumerate(batches):
    open(f'{w}/in/b{i:02d}.txt', 'w').write('\n'.join(b))
print(f"{len(ads)} ads in {len(batches)} batches; without text (not extractable): {len(e['no_text'])}, "
      f"of these active: {sum(a for _, a in e['no_text'])}")
