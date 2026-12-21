"""Download, filter and convert a page's images."""
import io
import os
import re
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

from PIL import Image

# Whole filename/path tokens that mark decoration rather than content. Matched
# as tokens, not substrings, so "bgcolor-study.jpg" or "lexicon.png" survive.
JUNK_TOKENS = {
    'logo', 'logos', 'icon', 'icons', 'favicon', 'sprite', 'sprites', 'social',
    'facebook', 'twitter', 'instagram', 'linkedin', 'youtube', 'tiktok',
    'button', 'btn', 'bg', 'spacer', 'pixel', 'tracking', 'badge', 'arrow',
    'chevron', 'loader', 'spinner', 'placeholder',
}
_SKIP_EXTS = {'.svg', '.ico'}
# Anything larger is a poster-sized print file or a decompression bomb.
MAX_PIXELS = 60_000_000
_FORMAT_EXT = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp', 'GIF': 'gif',
               'TIFF': 'tif', 'BMP': 'bmp', 'AVIF': 'avif'}


@dataclass
class ImageResult:
    url: str
    alt: str
    caption: str
    status: str            # saved | skipped | failed
    reason: str = ''
    filename: str = ''
    width: int = 0
    height: int = 0
    data: bytes = b''


def junk_reason(url):
    path = unquote(urlparse(url).path).lower()
    ext = os.path.splitext(path)[1]
    if ext in _SKIP_EXTS:
        return f"{ext} file"
    tokens = set(re.split(r'[^a-z0-9]+', path))
    hit = tokens & JUNK_TOKENS
    if hit:
        return f"decorative ({sorted(hit)[0]})"
    return ''


def _stem(url):
    base = os.path.basename(unquote(urlparse(url).path))
    stem = os.path.splitext(base)[0]
    stem = re.sub(r'[^a-z0-9]+', '-', stem.lower()).strip('-')
    return stem[:60].rstrip('-') or 'image'


def to_jpeg(image):
    """Convert any mode to RGB JPEG bytes, flattening transparency onto white
    (a plain convert('RGB') turns transparent areas black)."""
    if image.mode in ('RGBA', 'LA') or (image.mode == 'P' and 'transparency' in image.info):
        image = image.convert('RGBA')
        bg = Image.new('RGB', image.size, (255, 255, 255))
        bg.paste(image, mask=image.split()[-1])
        image = bg
    elif image.mode != 'RGB':
        image = image.convert('RGB')
    buf = io.BytesIO()
    image.save(buf, format='JPEG', quality=90)
    return buf.getvalue()


def process_images(refs, fetcher, min_w=200, min_h=150, keep_original=False,
                   budget=None):
    """Fetch and filter each ImageRef. Returns ImageResults in page order; saved
    ones carry bytes and a filename unique within the page.

    budget, if given, is a callable(n_bytes) -> bool that reserves bytes from a
    run-wide allowance; once it says no, remaining images are skipped."""
    results, used_names = [], set()
    for n, ref in enumerate(refs, start=1):
        res = ImageResult(url=ref.url, alt=ref.alt, caption=ref.caption, status='skipped')
        results.append(res)

        reason = junk_reason(ref.url)
        if reason:
            res.reason = reason
            continue
        try:
            raw, _ctype = fetcher.get_image(ref.url)
        except Exception as e:
            res.status, res.reason = 'failed', str(e)[:200]
            continue
        try:
            image = Image.open(io.BytesIO(raw))
            w, h = image.size
            res.width, res.height = w, h
            # Check the header's dimensions before decoding: a small file can
            # declare billions of pixels (a decompression bomb).
            if w * h > MAX_PIXELS:
                res.status, res.reason = 'failed', f"too many pixels ({w}x{h})"
                continue
            image.load()
        except Exception as e:  # PIL raises many types, incl. DecompressionBombError
            res.status, res.reason = 'failed', f"not a readable image: {e}"[:200]
            continue

        if w < min_w or h < min_h:
            res.reason = f"smaller than {min_w}x{min_h}"
            continue

        if keep_original and image.format in _FORMAT_EXT:
            data, ext = raw, _FORMAT_EXT[image.format]
        else:
            try:
                data, ext = to_jpeg(image), 'jpg'
            except Exception as e:
                res.status, res.reason = 'failed', f"conversion failed: {e}"[:200]
                continue

        if budget is not None and not budget(len(data)):
            res.reason = 'run image size limit reached'
            continue

        name = f"{n:02d}_{_stem(ref.url)}_{w}x{h}.{ext}"
        k = 2
        while name in used_names:
            name = f"{n:02d}_{_stem(ref.url)}_{w}x{h}-{k}.{ext}"
            k += 1
        used_names.add(name)
        res.status, res.filename, res.data = 'saved', name, data
    return results
