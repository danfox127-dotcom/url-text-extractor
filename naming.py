"""Pure naming helpers for extractor output files.

Kept in their own module so they can be tested without booting Streamlit.
"""
import hashlib
import re
from datetime import datetime
from urllib.parse import unquote, urlparse

# Page extensions that carry no meaning in a filename.
_PAGE_EXT_RE = re.compile(r'\.(?:html?|php|aspx?|jsp|cfm)$', re.IGNORECASE)

# Separators sites use to append their own name to a page title.
_TITLE_SEP_RE = re.compile(r'\s*\|\s*|\s+[–—]\s+|\s+-\s+|\s*::\s*')

# Longest slug we emit before truncating; leaves room in the filename for the
# index prefix and the .docx/.html extension.
MAX_SLUG_LEN = 78
_HASH_LEN = 6


def _slugify(text):
    """Lowercase, collapse every non-alphanumeric run to a single dash."""
    return re.sub(r'[^a-z0-9]+', '-', unquote(text).lower()).strip('-')


def url_slug(url):
    """Flatten a URL into an identifiable filename stem.

    https://www.cuimc.columbia.edu/research/labs/smith-lab -> research-labs-smith-lab

    Falls back to the domain for homepages. Over-length slugs are truncated with
    a short deterministic hash so distinct URLs never collide.
    """
    parsed = urlparse((url or '').strip())

    path = parsed.path or ''
    segments = [s for s in path.split('/') if s]
    if segments:
        segments[-1] = _PAGE_EXT_RE.sub('', segments[-1])

    slug = _slugify('-'.join(segments))

    if parsed.query:
        query_slug = _slugify(parsed.query)
        if query_slug:
            slug = f"{slug}-{query_slug}" if slug else query_slug

    if not slug:
        # Homepage (or a bare domain): name it after the host instead.
        host = re.sub(r'^www\.', '', parsed.netloc or parsed.path or '')
        host_slug = _slugify(host)
        slug = f"{host_slug}-home" if host_slug else 'page'

    if len(slug) > MAX_SLUG_LEN:
        digest = hashlib.sha1(slug.encode('utf-8')).hexdigest()[:_HASH_LEN]
        keep = MAX_SLUG_LEN - _HASH_LEN - 1
        slug = f"{slug[:keep].rstrip('-')}-{digest}"

    return slug


def dedupe_slugs(slugs):
    """Suffix repeats so every name in a batch is unique, preserving order."""
    used = set()
    out = []
    for slug in slugs:
        candidate = slug
        n = 1
        while candidate in used:
            n += 1
            candidate = f"{slug}-{n}"
        used.add(candidate)
        out.append(candidate)
    return out


def batch_zip_name(urls, stamp=None):
    """Name the archive after its domain, run time and page count."""
    stamp = stamp or datetime.now().strftime('%Y%m%d-%H%M')

    hosts = {re.sub(r'^www\.', '', urlparse(u).netloc) for u in urls if u}
    hosts.discard('')

    if len(hosts) == 1:
        label = _slugify(hosts.pop()) or 'extract'
    elif hosts:
        label = 'mixed'
    else:
        label = 'extract'

    count = len(urls)
    unit = 'page' if count == 1 else 'pages'
    return f"{label}_{stamp}_{count}{unit}.zip"


def clean_page_title(title):
    """Drop a trailing site name from a <title>, e.g. 'Smith Lab | CUIMC'."""
    text = re.sub(r'\s+', ' ', title or '').strip()
    # A leading/trailing separator is noise, never part of the page name.
    text = re.sub(r'^[\s|\-–—:]+|[\s|\-–—:]+$', '', text)

    matches = list(_TITLE_SEP_RE.finditer(text))
    if matches:
        last = matches[-1]
        head, tail = text[:last.start()].strip(), text[last.end():].strip()
        if head and tail:
            return head
    return text
