"""Local archive of listing images (ad images vanish when the ad is removed).

Every picture has a *large* file (archive/images/<name>, ≤ MAX_EDGE) and a *small* one
(archive/images-400/<name>.webp, ≤ SMALL_EDGE). The primary instance keeps only the small files for
good: the large ones are pulled to the NAS mirror and then deleted here (`offload.py`). Everything
that reads an image therefore goes through `image_path` (large if present, else small), and a
picture counts as archived if either file exists (`local_name`, `has_image`)."""
import hashlib
import io
import logging
import os
import threading

import requests

import db

try:
    from PIL import Image, ImageOps
except ImportError:                     # without Pillow images are stored unchanged
    Image = None

logger = logging.getLogger(__name__)

IMG_DIR = os.path.join(db.DATA_DIR, 'archive', 'images')
JPEG_QUALITY = 85
THUMB_W, THUMB_H = 384, 288     # px; card thumbnails are cropped to the card's 4:3 box (`.gallery` in index.html)
THUMB_DIR = os.path.join(db.DATA_DIR, 'archive', f'thumbs-{THUMB_W}x{THUMB_H}')
MAX_EDGE = 2000                 # px; larger photos are scaled down (aspect ratio kept)
SMALL_EDGE = 400                # px; the small variant every picture keeps on the primary instance
SMALL_QUALITY = 75              # WebP quality of the small variant
SMALL_DIR = os.path.join(db.DATA_DIR, 'archive', f'images-{SMALL_EDGE}')
_TYPES = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp', 'image/gif': '.gif'}


_REF_TABLES: list | None = None


def _ref_tables() -> list:
    """Quantisation tables (luminance, chrominance) of our own output quality."""
    global _REF_TABLES
    if _REF_TABLES is None:
        out = io.BytesIO()
        Image.new('RGB', (16, 16)).save(out, 'JPEG', quality=JPEG_QUALITY)
        q = Image.open(io.BytesIO(out.getvalue())).quantization
        _REF_TABLES = [list(q[i]) for i in sorted(q)]
    return _REF_TABLES


def _already_small_enough(src) -> bool:
    """A JPEG whose quantisation is at least as coarse as ours (quality <= JPEG_QUALITY, in every
    coefficient), within MAX_EDGE and upright: re-encoding cannot help, so it is kept as is."""
    if src.format != 'JPEG' or max(src.size) > MAX_EDGE:
        return False
    if src.getexif().get(0x0112, 1) != 1:
        return False
    tabs = getattr(src, 'quantization', None)
    if not tabs:
        return False
    return all(i in tabs and all(a >= b for a, b in zip(tabs[i], ref))
               for i, ref in enumerate(_ref_tables()))


def _has_transparency(im) -> bool:
    if im.mode in ('RGBA', 'LA', 'PA') or (im.mode == 'P' and 'transparency' in im.info):
        return im.convert('RGBA').getchannel('A').getextrema()[0] < 255
    return False


def _to_jpeg(data: bytes, ctype: str) -> tuple[bytes, str]:
    """Re-encode *data* as JPEG (quality 85) with EXIF orientation applied. GIFs and images that really
    use transparency stay untouched; a JPEG that does not get smaller (or an undecodable image) too."""
    if Image is None or ctype == 'image/gif':
        return data, ctype
    try:
        src = Image.open(io.BytesIO(data))
        if _has_transparency(src) or _already_small_enough(src):
            return data, ctype
        im = ImageOps.exif_transpose(src)
        if im.mode != 'RGB':
            im = im.convert('RGB')
        if max(im.size) > MAX_EDGE:
            im.thumbnail((MAX_EDGE, MAX_EDGE), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, 'JPEG', quality=JPEG_QUALITY, optimize=True)
    except Exception as e:
        logger.warning('Image re-encode failed: %s', e)
        return data, ctype
    if out.tell() >= len(data):                 # e.g. flat graphics: keep the smaller original
        return data, ctype
    return out.getvalue(), 'image/jpeg'


def download_image(url: str, store_as: str | None = None) -> str | None:
    """Store *url* under archive/images/<sha1(url)>.<ext>; returns the file name
    (reuses an existing file). With *store_as* the file is keyed by that URL instead (a small stand-in
    saved as the "large" file of a picture whose large variant is not available). None on failure."""
    key = hashlib.sha1((store_as or url).encode()).hexdigest()
    os.makedirs(IMG_DIR, exist_ok=True)
    if name := _existing(key):
        return name
    try:
        r = requests.get(url, timeout=20, headers={'User-Agent': 'Mozilla/5.0'})
        ctype = r.headers.get('content-type', '').split(';')[0].strip()
        if r.status_code != 200 or ctype not in _TYPES or len(r.content) < 200:
            return None
    except Exception as e:
        logger.warning('Image download failed %s: %s', url, e)
        return None
    data, ctype = _to_jpeg(r.content, ctype)
    name = key + _TYPES[ctype]
    with open(os.path.join(IMG_DIR, name), 'wb') as f:
        f.write(data)
    db.mark_image_checked(name)                 # already processed, never re-encode it again
    make_small(name)
    return name


def _existing(key: str) -> str | None:
    """Name of the archived picture with this key — large file or (offloaded) small one only."""
    for ext in _TYPES.values():
        name = key + ext
        if os.path.exists(os.path.join(IMG_DIR, name)) or os.path.exists(small_path(name)):
            return name
    return None


def local_name(url: str) -> str | None:
    """File name of an already archived copy of *url*, if any (no download)."""
    return _existing(hashlib.sha1(url.encode()).hexdigest())


def _safe(name: str | None) -> bool:
    return bool(name) and '/' not in name and not name.startswith('.')


def small_path(name: str) -> str:
    return os.path.join(SMALL_DIR, name + '.webp')


def image_path(name: str | None) -> str | None:
    """Best file on disk for archived picture *name*: the large one, else its small variant."""
    if not _safe(name):
        return None
    for p in (os.path.join(IMG_DIR, name), small_path(name)):
        if os.path.exists(p):
            return p
    return None


def has_image(name: str | None) -> bool:
    return image_path(name) is not None


def make_small(name: str) -> str | None:
    """Create the small variant (WebP, longest edge ≤ SMALL_EDGE, transparency kept) of large file
    *name* if it is missing. Returns its path, or None if it cannot be made."""
    if Image is None or not _safe(name):
        return None
    out = small_path(name)
    if os.path.exists(out):
        return out
    tmp = f'{out}.{os.getpid()}.{threading.get_ident()}.tmp'
    try:
        with Image.open(os.path.join(IMG_DIR, name)) as src:
            im = ImageOps.exif_transpose(src)
            im = im.convert('RGBA' if _has_transparency(im) else 'RGB')
            im.thumbnail((SMALL_EDGE, SMALL_EDGE), Image.LANCZOS)
            os.makedirs(SMALL_DIR, exist_ok=True)
            im.save(tmp, 'WEBP', quality=SMALL_QUALITY, method=6)
        os.replace(tmp, out)
        return out
    except FileNotFoundError:
        return None
    except Exception as e:
        _remove(tmp)                    # e.g. disk full: no half-written file left behind
        logger.warning('Small variant failed for %s: %s', name, e)
        return None


_EXT_TYPES = {v: k for k, v in _TYPES.items()}


def recompress(name: str) -> str:
    """Bring an already archived image to the current storage format (see `_to_jpeg`) and return its
    (possibly new) file name. A converted PNG/WebP becomes `<key>.jpg`; the DB references are updated
    before the old file is removed. Every file is processed once (`db.image_checked`)."""
    if not name:
        return name
    v = db.image_checked_version(name)
    if v >= db.IMAGE_PIPELINE:
        return name
    path = os.path.join(IMG_DIR, name)
    key, ext = os.path.splitext(name)
    if v and Image is not None:                 # processed by an older version: only the new size cap is missing
        try:
            with Image.open(path) as im:
                if max(im.size) <= MAX_EDGE:
                    db.mark_image_checked(name)
                    return name
        except Exception:
            return name
    try:
        with open(path, 'rb') as f:
            data = f.read()
    except OSError:
        return name
    new_data, ctype = _to_jpeg(data, _EXT_TYPES.get(ext, 'image/jpeg'))
    if new_data is data:                        # nothing to gain / must stay as is
        db.mark_image_checked(name)
        return name
    new_name = key + '.jpg'
    new_path = os.path.join(IMG_DIR, new_name)
    if new_name != name and os.path.exists(new_path):   # a jpg of this URL already exists: leave it
        db.mark_image_checked(name)
        return name
    tmp = f'{new_path}.{os.getpid()}.{threading.get_ident()}.tmp'
    with open(tmp, 'wb') as f:
        f.write(new_data)
    os.replace(tmp, new_path)
    db.mark_image_checked(new_name)
    if new_name != name:
        db.rename_image_file(name, new_name)
        try:
            os.remove(path)
        except OSError:
            pass
        _remove(small_path(name))
    _remove(small_path(new_name))           # re-made from the new file
    make_small(new_name)
    logger.info('Image %s: %d → %d bytes', new_name, len(data), len(new_data))
    return new_name


def thumbnail(name: str) -> str | None:
    """Path of the card thumbnail (JPEG, centre-cropped to the card's 4:3 box, at most THUMB_W x THUMB_H) of archived image *name*, created on first
    use from the archived file and cached in archive/thumbs-<w>x<h>/<stem>.jpg (the stem survives a PNG→JPG
    conversion of the original). Transparency is flattened onto white. None if it cannot be made."""
    if Image is None or not _safe(name):
        return None
    out = os.path.join(THUMB_DIR, os.path.splitext(name)[0] + '.jpg')
    if os.path.exists(out):
        return out
    if not (src := image_path(name)):
        return None
    try:
        im = ImageOps.exif_transpose(Image.open(src))
        if _has_transparency(im):
            im = im.convert('RGBA')
            bg = Image.new('RGB', im.size, (255, 255, 255))
            bg.paste(im, mask=im.getchannel('A'))
            im = bg
        im = im.convert('RGB')
        w, h = im.size                    # centre crop to 4:3 = what `object-fit: cover` would show
        if w * THUMB_H > h * THUMB_W:
            nw = round(h * THUMB_W / THUMB_H)
            im = im.crop(((w - nw) // 2, 0, (w - nw) // 2 + nw, h))
        else:
            nh = round(w * THUMB_H / THUMB_W)
            im = im.crop((0, (h - nh) // 2, w, (h - nh) // 2 + nh))
        if im.width > THUMB_W:            # never enlarge
            im = im.resize((THUMB_W, THUMB_H), Image.LANCZOS)
        os.makedirs(THUMB_DIR, exist_ok=True)
        tmp = f'{out}.{os.getpid()}.{threading.get_ident()}.tmp'
        im.save(tmp, 'JPEG', quality=JPEG_QUALITY, optimize=True)
        os.replace(tmp, out)
        return out
    except Exception as e:
        logger.warning('Thumbnail failed for %s: %s', name, e)
        return None


def best_image_file(source, image_url: str | None, image_file: str | None) -> str | None:
    """File the card thumbnail is made from: the large variant of the ad's picture if archived (search
    cards only carry a tiny one), else the archived card file."""
    if image_url:
        try:
            if name := local_name(source.full_image_url(image_url)):
                return name
        except Exception:
            pass
    return image_file


def _remove(path: str):
    try:
        os.remove(path)
    except OSError:
        pass


def picture_name(source, url: str) -> str | None:
    """Archived picture shown at *url* on an ad page: the URL itself or — for the site's own
    thumbnail/gallery sizes — the large variant it maps to (`Source.full_image_url`)."""
    if name := local_name(url):
        return name
    try:
        full = source.full_image_url(url) if source else url
    except Exception:
        return None
    return local_name(full) if full != url else None


def remove_image(name: str):
    """Delete an archived picture, large and small file (its thumbnail, if any, is kept)."""
    _remove(os.path.join(IMG_DIR, name))
    _remove(small_path(name))


def promote_preview(preview: str, full_url: str) -> str:
    """A small preview without a large variant becomes the picture's "large" file (name keyed by
    *full_url*), so everything — gallery, archive page, thumbnail — finds it there. Returns the new name."""
    ext = os.path.splitext(preview)[1]
    new = hashlib.sha1(full_url.encode()).hexdigest() + ext
    if new == preview:
        return preview
    if has_image(new):                                    # lost a race: the large file is there already
        remove_image(preview)
        return new
    moved = False
    for old_p, new_p in ((os.path.join(IMG_DIR, preview), os.path.join(IMG_DIR, new)),
                         (small_path(preview), small_path(new))):
        if os.path.exists(old_p):
            os.replace(old_p, new_p)
            moved = True
    if moved:
        db.rename_image_file(preview, new)
        make_small(new)
    return new
