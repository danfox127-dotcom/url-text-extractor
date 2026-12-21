"""Turn user input (pasted lists, crawl exports, sitemaps) into a URL list."""
import html
import io
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

import pandas as pd

MAX_URLS = int(os.environ.get('MAX_URLS_PER_RUN', '500'))

_NON_HTML_EXTS = {
    '.pdf', '.jpg', '.jpeg', '.png', '.gif', '.svg', '.webp', '.avif',
    '.zip', '.gz', '.tar', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.csv',
    '.mp4', '.mp3', '.avi', '.mov', '.wav', '.ogg', '.ics', '.txt',
    '.ico', '.json', '.xml', '.js', '.css', '.woff', '.woff2', '.ttf',
}

# Column names crawl tools and CMS exports use for the page URL, best first.
_URL_COLUMNS = ['address', 'url', 'page url', 'page', 'loc', 'link', 'full url',
                'canonical link element 1', 'landing page']


def is_likely_html(url):
    path = urlparse(url).path.lower().rstrip('/')
    return os.path.splitext(path)[1] not in _NON_HTML_EXTS


def _looks_like_url(value):
    return isinstance(value, str) and value.strip().lower().startswith(('http://', 'https://'))


def dedupe(urls):
    seen, out = set(), []
    for u in urls:
        key = u.rstrip('/') if urlparse(u).path not in ('', '/') else u
        if key not in seen:
            seen.add(key)
            out.append(u)
    return out


_BARE_DOMAIN_RE = re.compile(r'^(?:[\w-]+\.)+[a-z]{2,}(?:[/?#]|$)', re.I)


def _trim(u):
    u = u.strip().strip('"\'<>').rstrip('.,;:')
    if u.endswith(')') and u.count('(') < u.count(')'):
        u = u[:-1]
    return u


def parse_pasted(text):
    """One URL per line; also tolerates commas/tabs (pasted spreadsheet rows)
    and bare 'www.example.org/page' without a scheme."""
    urls = []
    for token in re.split(r'[\s,]+', text or ''):
        token = _trim(token)
        if not token:
            continue
        if token.lower().startswith(('http://', 'https://')):
            urls.append(token)
        elif _BARE_DOMAIN_RE.match(token):
            urls.append('https://' + token)
    return dedupe(urls)


def parse_sitemap(xml_text):
    """Return (page_urls, child_sitemap_urls) from a sitemap or sitemap index."""
    locs = [html.unescape(m.strip()) for m in
            re.findall(r'<(?:\w+:)?loc>\s*(.*?)\s*</(?:\w+:)?loc>', xml_text or '', re.S | re.I)]
    if re.search(r'<(?:\w+:)?sitemapindex\b', xml_text or '', re.I):
        return [], locs
    return locs, []


@dataclass
class CrawlTable:
    df: pd.DataFrame
    url_column: str
    is_screaming_frog: bool
    notes: list = field(default_factory=list)


def _read_table(name, data, skiprows=0):
    if name.lower().endswith(('.xlsx', '.xls')):
        return pd.read_excel(io.BytesIO(data), skiprows=skiprows, dtype=str)
    text = data.decode('utf-8-sig', errors='replace')
    sep = '\t' if text.split('\n', 1)[0].count('\t') > text.split('\n', 1)[0].count(',') else ','
    return pd.read_csv(io.StringIO(text), skiprows=skiprows, dtype=str, sep=sep,
                       on_bad_lines='skip')


def detect_url_column(df):
    lower = {str(c).strip().lower(): c for c in df.columns}
    for name in _URL_COLUMNS:
        if name in lower:
            col = lower[name]
            if df[col].dropna().map(_looks_like_url).mean() > 0.5:
                return col
    for col in df.columns:
        values = df[col].dropna()
        if len(values) and values.map(_looks_like_url).mean() > 0.5:
            return col
    return None


def read_crawl_file(name, data):
    """Read a Screaming Frog / Sitebulb / CMS inventory export (CSV or XLSX).
    Older Screaming Frog exports put a title row ('Internal - HTML') above the
    header, so try skipping a couple of rows if the first read has no URLs."""
    last_error = None
    for skip in (0, 1, 2):
        try:
            df = _read_table(name, data, skiprows=skip)
        except Exception as e:
            last_error = e
            continue
        col = detect_url_column(df)
        if col is not None:
            cols = {str(c).strip().lower() for c in df.columns}
            is_sf = 'address' in cols and ('status code' in cols or 'indexability' in cols
                                            or 'content type' in cols)
            return CrawlTable(df=df, url_column=col, is_screaming_frog=is_sf)
    raise ValueError(f"No column of URLs found in {name}"
                     + (f" ({last_error})" if last_error else ''))


def _col(df, name):
    for c in df.columns:
        if str(c).strip().lower() == name:
            return c
    return None


def crawl_urls(table, url_column=None, only_ok=True, only_html=True, only_indexable=False):
    """URLs from a crawl table, applying Screaming Frog's columns as filters
    when present. Returns (urls, notes) where notes explain what was dropped."""
    df = table.df
    col = url_column or table.url_column
    notes = []
    mask = df[col].map(_looks_like_url)

    def apply(column_name, predicate, label):
        nonlocal mask
        c = _col(df, column_name)
        if c is None:
            return
        keep = df[c].fillna('').map(predicate)
        dropped = int((mask & ~keep).sum())
        if dropped:
            notes.append(f"{dropped} {label}")
        mask = mask & keep

    if only_html:
        apply('content type', lambda v: 'html' in v.lower() or not v, 'non-HTML rows')
    if only_ok:
        apply('status code', lambda v: v.strip() in ('200', '200.0') or not v.strip(), 'non-200 rows')
    if only_indexable:
        apply('indexability', lambda v: v.strip().lower() in ('indexable', ''), 'non-indexable rows')

    urls = dedupe([u.strip() for u in df.loc[mask, col]])
    return urls, notes


def filter_urls(urls, include='', exclude='', html_only=True):
    """Apply path include/exclude filters (comma-separated substrings) and the
    HTML-extension check. Returns (kept, skipped_with_reason)."""
    inc = [p.strip() for p in (include or '').split(',') if p.strip()]
    exc = [p.strip() for p in (exclude or '').split(',') if p.strip()]
    kept, skipped = [], []
    for u in urls:
        if inc and not any(p in u for p in inc):
            skipped.append((u, 'not in include paths'))
        elif any(p in u for p in exc):
            skipped.append((u, 'matched exclude paths'))
        elif html_only and not is_likely_html(u):
            skipped.append((u, 'not an HTML page'))
        else:
            kept.append(u)
    return kept, skipped
