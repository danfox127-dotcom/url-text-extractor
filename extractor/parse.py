"""Turn a page's HTML into structured content, metadata and image references.

Pure functions over HTML strings: no network, so everything here is tested
against fixtures.

A page's content is a list of chunks. Each chunk is a dict with a 'tag':
  p, h1-h6, blockquote, figcaption   -> 'runs'
  li                                 -> 'runs', 'list' (ul|ol), 'level', 'number', 'list_id'
  table                              -> 'rows' (list of lists of str), 'header' (bool)
A run is {'text', 'bold', 'italic', 'href'}; a line break is a run whose text is '\n'.
"""
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup, Comment, NavigableString

from naming import clean_page_title, url_slug

BLOCK_TAGS = ['p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'blockquote',
              'figcaption', 'table', 'dt', 'dd', 'pre']
_HEADING_RE = re.compile(r'^h[1-6]$')

# Always site chrome or non-content, wherever it appears.
_STRIP_ALWAYS = ['script', 'style', 'nav', 'form', 'iframe', 'noscript', 'svg',
                 'button', 'template', 'select', 'input', 'textarea']
# Screen-reader-only helpers ("Skip to main content", "opens in a new window").
_HIDDEN_CLASSES = {'visually-hidden', 'sr-only', 'element-invisible', 'skip-link',
                   'screen-reader-text', 'show-on-focus'}
_INLINE_SKIP = {'img', 'picture', 'video', 'audio', 'object', 'embed', 'canvas', 'map'}


@dataclass
class ImageRef:
    url: str
    alt: str = ''
    caption: str = ''


@dataclass
class ParsedPage:
    url: str
    title: str                      # best page name: h1, else cleaned <title>, else slug
    chunks: list
    meta: dict = field(default_factory=dict)
    images: list = field(default_factory=list)   # ImageRef, in page order
    warnings: list = field(default_factory=list)

    @property
    def word_count(self):
        return count_words(self.chunks)


_CONTROL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


def _ws(text):
    # Control characters are invalid in .docx XML and never meaningful text.
    return re.sub(r'\s+', ' ', _CONTROL_RE.sub('', text or ''))


_SAFE_SCHEMES = {'http', 'https', 'mailto', 'tel'}
_URL_JUNK_RE = re.compile(r'[\x00-\x20\x7f]')


def _abs_href(href, base):
    """Absolute link target, or None. Allow-lists schemes after resolving, so
    'java\tscript:' and similar tricks cannot reach the HTML export."""
    href = (href or '').strip()
    if not href or href.startswith('#'):
        return None
    resolved = urljoin(base, href)
    scheme = urlparse(_URL_JUNK_RE.sub('', resolved)).scheme.lower()
    if scheme not in _SAFE_SCHEMES:
        return None
    return resolved


def normalize_url(u):
    try:
        return urlunparse(urlparse(u)._replace(fragment=''))
    except Exception:
        return u


# ---------------------------------------------------------------- inline runs

def _collect_runs(el, base, runs, bold=False, italic=False, href=None, skip=()):
    for child in el.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            text = _ws(str(child))
            if text:
                runs.append({'text': text, 'bold': bold, 'italic': italic, 'href': href})
            continue
        name = (child.name or '').lower()
        if name in skip or name in _INLINE_SKIP:
            continue
        if name == 'br':
            runs.append({'text': '\n', 'bold': False, 'italic': False, 'href': None})
            continue
        b = bold or name in ('b', 'strong')
        i = italic or name in ('em', 'i', 'cite')
        h = _abs_href(child.get('href'), base) if name == 'a' else href
        _collect_runs(child, base, runs, b, i, h, skip)


def _tidy_runs(runs):
    """Merge same-style neighbours and fix whitespace at run boundaries, so
    'Hello <b>world</b>' keeps its space and nothing doubles up."""
    out = []
    for r in runs:
        r = dict(r)
        if r['text'] == '\n':
            if out and out[-1]['text'] != '\n':
                out[-1]['text'] = out[-1]['text'].rstrip(' ')
            out.append(r)
            continue
        prev = out[-1]['text'] if out else '\n'
        if prev.endswith(' ') or prev == '\n':
            r['text'] = r['text'].lstrip(' ')
        if not r['text']:
            continue
        if out and out[-1]['text'] != '\n' and all(
                out[-1][k] == r[k] for k in ('bold', 'italic', 'href')):
            out[-1]['text'] += r['text']
        else:
            out.append(r)
    # Trim the chunk's edges, including stray leading/trailing line breaks.
    while out and out[0]['text'] == '\n':
        out.pop(0)
    while out and out[-1]['text'] == '\n':
        out.pop()
    if out:
        out[0]['text'] = out[0]['text'].lstrip(' ')
        out[-1]['text'] = out[-1]['text'].rstrip(' ')
    # A link's text may have been only whitespace that got trimmed away.
    out = [r for r in out if r['text']]
    # Whitespace-only runs can still have a style (e.g. ' ' inside <b>);
    # demote them so exporters never emit an empty bold/link.
    for r in out:
        if not r['text'].strip() and r['text'] != '\n':
            r.update(bold=False, italic=False, href=None)
    return out


def runs_text(runs):
    return ''.join(r['text'] for r in runs)


def inline_runs(el, base, skip=()):
    runs = []
    _collect_runs(el, base, runs, skip=skip)
    return _tidy_runs(runs)


# ----------------------------------------------------------------- structure

def _table_rows(table):
    rows = []
    for tr in table.find_all('tr'):
        if tr.find_parent('table') is not table:
            continue
        cells = [_ws(c.get_text(' ', strip=True)).strip()
                 for c in tr.find_all(['th', 'td'], recursive=False)]
        if any(cells):
            rows.append(cells)
    first = table.find('tr')
    header = bool(first and first.find('th', recursive=False))
    width = max((len(r) for r in rows), default=0)
    rows = [r + [''] * (width - len(r)) for r in rows]
    return rows, header


def _list_info(li):
    parent = li.find_parent(['ul', 'ol'])
    list_type = parent.name if parent else 'ul'
    level = max(0, len(li.find_parents(['ul', 'ol'])) - 1)
    number = None
    if list_type == 'ol':
        try:
            start = int(parent.get('start', 1))
        except (TypeError, ValueError):
            start = 1
        siblings = [c for c in parent.find_all('li', recursive=False)]
        number = start + (siblings.index(li) if li in siblings else 0)
    return parent, list_type, min(level, 2), number


def _direct_inline_runs(div, base):
    """Text sitting directly in a <div> (not inside any block tag). CMSs often
    put whole paragraphs straight into divs; without this they vanish."""
    runs = []
    for child in div.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            text = _ws(str(child))
            if text:
                runs.append({'text': text, 'bold': False, 'italic': False, 'href': None})
            continue
        name = (child.name or '').lower()
        if name in ('a', 'strong', 'b', 'em', 'i', 'span', 'br', 'small', 'sup', 'sub', 'abbr', 'cite'):
            if child.find(BLOCK_TAGS + ['div']):
                continue
            wrapper_runs = []
            _collect_runs(_Wrap(child), base, wrapper_runs)
            runs.extend(wrapper_runs)
    return _tidy_runs(runs)


class _Wrap:
    """Lets _collect_runs treat a single element as the only child."""
    def __init__(self, el):
        self.children = [el]


def _is_hidden(el):
    classes = set(el.get('class') or [])
    return bool(classes & _HIDDEN_CLASSES) or el.get('aria-hidden') == 'true' or el.has_attr('hidden')


def _decompose_all(elements):
    # Collected up front, so a later element may sit inside one already removed.
    for el in elements:
        if not el.decomposed:
            el.decompose()


def _strip_chrome(soup):
    _decompose_all(soup.find_all(_STRIP_ALWAYS))
    _decompose_all([el for el in soup.find_all(True) if _is_hidden(el)])
    # Site header/footer/aside live outside main/article; an <article> can
    # have its own <header> holding the page h1, which must survive.
    _decompose_all([
        el for el in soup.find_all(['header', 'footer', 'aside'])
        if not el.find_parent(['main', 'article'])
        and not el.find_parent(attrs={'role': 'main'})
    ])


def _content_root(soup, selector, warnings):
    if selector:
        try:
            found = soup.select_one(selector)
        except Exception as e:  # bad CSS from the user
            found = None
            warnings.append(f"content selector {selector!r} is invalid: {e}")
        if found is not None:
            return found
        warnings.append(f"content selector {selector!r} matched nothing; used the default")
    return (soup.find('main') or soup.find(attrs={'role': 'main'})
            or soup.find('article') or soup.body or soup)


def _extract_chunks(root, base):
    chunks = []
    list_ids = {}  # id(<ul>/<ol>) -> sequence number, so adjacent lists stay separate
    for el in root.find_all(BLOCK_TAGS + ['div']):
        name = el.name
        nearest = el.find_parent(BLOCK_TAGS)
        if name == 'div':
            if nearest is not None:
                continue
            runs = _direct_inline_runs(el, base)
            if runs_text(runs).strip():
                chunks.append({'tag': 'p', 'runs': runs})
            continue
        if nearest is not None and not (name == 'li' and nearest.name == 'li'):
            continue

        if name == 'table':
            rows, header = _table_rows(el)
            if rows:
                chunks.append({'tag': 'table', 'rows': rows, 'header': header})
            continue

        if name == 'li':
            runs = inline_runs(el, base, skip=('ul', 'ol'))
            if runs_text(runs).strip():
                parent, list_type, level, number = _list_info(el)
                list_id = list_ids.setdefault(id(parent), len(list_ids))
                chunks.append({'tag': 'li', 'runs': runs, 'list': list_type,
                               'level': level, 'number': number, 'list_id': list_id})
            continue

        tag = {'dt': 'p', 'dd': 'p', 'pre': 'p'}.get(name, name)
        runs = inline_runs(el, base)
        if runs_text(runs).strip():
            chunks.append({'tag': tag, 'runs': runs})
    return chunks


def count_words(chunks):
    n = 0
    for c in chunks:
        if c['tag'] == 'table':
            n += sum(len(cell.split()) for row in c['rows'] for cell in row)
        else:
            n += len(runs_text(c['runs']).split())
    return n


# -------------------------------------------------------------------- images

def _parse_srcset(value):
    """Candidate URLs from a srcset, largest width first."""
    candidates = []
    for part in (value or '').split(','):
        segs = part.strip().split()
        if not segs:
            continue
        width = 0
        if len(segs) > 1:
            d = segs[1]
            try:
                width = int(d[:-1]) if d.endswith('w') else int(float(d[:-1]) * 1000) if d.endswith('x') else 0
            except ValueError:
                width = 0
        candidates.append((segs[0], width))
    candidates.sort(key=lambda c: c[1], reverse=True)
    return [c[0] for c in candidates]


def _img_candidate(img, base):
    srcsets = []
    picture = img.find_parent('picture')
    if picture is not None:
        for source in picture.find_all('source'):
            t = (source.get('type') or '').lower()
            if t and not t.startswith('image/'):
                continue
            srcsets.append(source.get('srcset') or source.get('data-srcset'))
    srcsets += [img.get('srcset'), img.get('data-srcset')]
    for s in srcsets:
        for cand in _parse_srcset(s):
            if not cand.startswith('data:'):
                return urljoin(base, cand)
    for attr in ('data-src', 'data-original', 'data-lazy', 'data-lazy-src', 'src'):
        val = (img.get(attr) or '').strip()
        if val and not val.startswith('data:'):
            return urljoin(base, val.split()[0])
    return None


def find_images(root, base):
    refs, seen = [], set()
    for img in root.find_all('img'):
        url = _img_candidate(img, base)
        if not url:
            continue
        key = normalize_url(url)
        if key in seen:
            continue
        seen.add(key)
        caption = ''
        figure = img.find_parent('figure')
        if figure is not None:
            fc = figure.find('figcaption')
            if fc is not None:
                caption = _ws(fc.get_text(' ', strip=True)).strip()
        refs.append(ImageRef(url=url, alt=_ws(img.get('alt') or '').strip(), caption=caption))
    return refs


# ---------------------------------------------------------------------- main

def _meta_content(soup, **attrs):
    tag = soup.find('meta', attrs=attrs)
    return _ws(tag.get('content', '')).strip() if tag else ''


def parse_page(html, url, final_url=None, content_selector=None, image_scope='content'):
    """Parse a page. image_scope is 'content' (the main content area only) or
    'page' (every <img> on the page, including header and footer)."""
    soup = BeautifulSoup(html, 'html.parser')
    warnings = []

    base = final_url or url
    base_tag = soup.find('base', href=True)
    if base_tag:
        base = urljoin(base, base_tag['href'])

    title_tag = soup.find('title')
    title_tag_text = _ws(title_tag.get_text()).strip() if title_tag else ''
    canonical = soup.find('link', rel=lambda v: v and 'canonical' in (v if isinstance(v, list) else [v]))
    html_tag = soup.find('html')
    meta = {
        'title_tag': title_tag_text,
        'meta_description': _meta_content(soup, name='description'),
        'meta_robots': _meta_content(soup, name='robots'),
        'canonical': urljoin(base, canonical['href']) if canonical and canonical.get('href') else '',
        'og_image': _meta_content(soup, property='og:image'),
        'lang': (html_tag.get('lang') or '') if html_tag else '',
    }

    page_images = find_images(soup, base) if image_scope == 'page' else None

    _strip_chrome(soup)
    root = _content_root(soup, content_selector, warnings)

    h1 = root.find('h1') or soup.find('h1')
    h1_text = _ws(h1.get_text(' ', strip=True)).strip() if h1 else ''
    meta['h1'] = h1_text
    title = h1_text or clean_page_title(title_tag_text) or url_slug(url)

    chunks = _extract_chunks(root, base)
    # The exporters print the title as the document heading; drop the
    # identical h1 so it does not appear twice.
    for i, c in enumerate(chunks):
        if c['tag'] == 'h1':
            if runs_text(c['runs']).strip() == title:
                chunks.pop(i)
            break

    images = page_images if page_images is not None else find_images(root, base)
    return ParsedPage(url=url, title=title, chunks=chunks, meta=meta,
                      images=images, warnings=warnings)
