"""Tests for the extraction engine. Run with: python -m pytest tests/"""
import csv
import io
import os
import sys
import zipfile

import pytest
from docx import Document
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from extractor import inputs
from extractor.batch import RunOptions, run_batch
from extractor.exporters import create_html, create_markdown, create_word_doc
from extractor.fetch import FetchError, PageResponse, check_url_allowed
from extractor.images import junk_reason, process_images, to_jpeg
from extractor.parse import ImageRef, parse_page, runs_text

FIXTURE = os.path.join(os.path.dirname(__file__), 'fixtures', 'drupal_page.html')
PAGE_URL = 'https://www.cuimc.columbia.edu/patient-care/cardiology'


@pytest.fixture(scope='module')
def html():
    with open(FIXTURE, encoding='utf-8') as f:
        return f.read()


@pytest.fixture
def page(html):
    return parse_page(html, PAGE_URL)


def texts(page, tag=None):
    return [runs_text(c['runs']) for c in page.chunks if 'runs' in c and (tag is None or c['tag'] == tag)]


# ------------------------------------------------------------------ parsing

def test_title_is_article_h1_not_site_branding(page):
    assert page.title == 'Cardiology Clinic'


def test_title_h1_not_duplicated_in_body(page):
    assert 'Cardiology Clinic' not in texts(page, 'h1')


def test_metadata(page):
    assert page.meta['meta_description'] == 'Heart care at CUIMC.'
    assert page.meta['canonical'] == PAGE_URL
    assert page.meta['title_tag'].startswith('Cardiology Clinic |')
    assert page.meta['lang'] == 'en'


def test_spaces_survive_inline_formatting(page):
    assert texts(page)[0] == 'Hello world, see our contact page.'


def test_links_are_absolute_and_keep_formatting(page):
    runs = page.chunks[0]['runs']
    bold = [r for r in runs if r['bold']]
    assert bold and bold[0]['text'] == 'world'
    italic_link = [r for r in runs if r['italic'] and r['href']]
    assert italic_link[0]['href'] == 'https://www.cuimc.columbia.edu/contact'


def test_line_breaks(page):
    assert 'Line one\nLine two' in texts(page)


def test_loose_div_text_is_kept(page):
    assert 'Loose text in a div with a link.' in texts(page)


def test_chrome_and_hidden_text_removed(page):
    joined = ' '.join(texts(page))
    for junk in ('Skip to main content', 'Footer text', 'Home', 'var x'):
        assert junk not in joined


def test_nested_and_ordered_lists(page):
    lis = [(runs_text(c['runs']), c['list'], c['level'], c['number'])
           for c in page.chunks if c['tag'] == 'li']
    assert lis == [
        ('Echo', 'ul', 0, None), ('Stress echo', 'ul', 1, None), ('TEE', 'ul', 1, None),
        ('Holter', 'ul', 0, None), ('First', 'ol', 0, 1), ('Second', 'ol', 0, 2),
        ('Fifth', 'ol', 0, 5),
    ]


def test_tables_and_small_headings(page):
    table = next(c for c in page.chunks if c['tag'] == 'table')
    assert table['rows'] == [['Day', 'Hours'], ['Mon', '9–5']]
    assert table['header'] is True
    assert texts(page, 'h5') == ['Small heading']


def test_images_from_content_area_only(page):
    urls = [i.url for i in page.images]
    assert urls[0] == 'https://www.cuimc.columbia.edu/files/heart-1600.webp'  # largest <picture> source
    assert 'https://www.cuimc.columbia.edu/files/lazy-photo.jpg' in urls      # data-src over data: URI
    assert not any('logo' in u or 'footer' in u or 'banner' in u for u in urls)
    assert page.images[0].alt == 'A heart model'
    assert page.images[0].caption == 'The heart, illustrated.'


def test_whole_page_image_scope(html):
    p = parse_page(html, PAGE_URL, image_scope='page')
    urls = [i.url for i in p.images]
    assert any('footer-photo' in u for u in urls)
    assert any('header-banner' in u for u in urls)


def test_content_selector_and_bad_selector(html):
    p = parse_page(html, PAGE_URL, content_selector='.region-content')
    assert p.title == 'Cardiology Clinic'  # falls back to page h1 outside the region
    assert texts(p)[0].startswith('Hello world')
    bad = parse_page(html, PAGE_URL, content_selector='.does-not-exist')
    assert bad.warnings and 'matched nothing' in bad.warnings[0]


def test_title_falls_back_to_title_tag_then_slug():
    p = parse_page('<title>Smith Lab | CUIMC</title><p>x</p>', 'https://x.org/labs/smith')
    assert p.title == 'Smith Lab'
    p = parse_page('<p>x</p>', 'https://x.org/labs/smith')
    assert p.title == 'labs-smith'


def test_article_header_h1_survives_but_site_header_does_not():
    html = ('<header><h1>Site</h1></header><main><article><header><h1>Real</h1></header>'
            '<p>Body</p></article></main>')
    assert parse_page(html, 'https://x.org/a').title == 'Real'


# ----------------------------------------------------------------- exports

def test_word_export(page):
    doc = Document(io.BytesIO(create_word_doc(page, source_url=PAGE_URL)))
    paras = [p.text for p in doc.paragraphs]
    assert paras[0] == 'Cardiology Clinic'
    assert 'Hello world, see our contact page.' in paras
    assert '1.\tFirst' in paras and '5.\tFifth' in paras
    assert len(doc.tables) == 1 and doc.tables[0].cell(1, 1).text == '9–5'
    rels = [r.target_ref for r in doc.part.rels.values() if r.is_external]
    assert 'https://www.cuimc.columbia.edu/contact' in rels


def test_html_export(page):
    out = create_html(page, source_url=PAGE_URL).decode()
    assert ('<p>Hello <strong>world</strong>, see <a href="https://www.cuimc.columbia.edu/contact">'
            'our <em>contact</em> page</a>.</p>') in out
    assert '<ul><li>Echo<ul><li>Stress echo</li><li>TEE</li></ul></li><li>Holter</li></ul>' \
        in out.replace('\n', '')
    assert '<ol start="5"><li>Fifth</li></ol>' in out.replace('\n', '')
    assert '<th>Day</th>' in out


def test_markdown_export(page):
    md = create_markdown(page, source_url=PAGE_URL).decode()
    assert md.startswith('# Cardiology Clinic\n')
    assert 'Hello **world**, see [our *contact* page](https://www.cuimc.columbia.edu/contact).' in md
    assert '- Echo\n    - Stress echo' in md
    assert '5. Fifth' in md
    assert '| Day | Hours |' in md


# ------------------------------------------------------------------ images

def _png(w, h, mode='RGBA'):
    buf = io.BytesIO()
    Image.new(mode, (w, h), (255, 0, 0, 0) if mode == 'RGBA' else 0).save(buf, format='PNG')
    return buf.getvalue()


def test_junk_filter_uses_tokens_not_substrings():
    assert junk_reason('https://x.org/files/icons/phone.png')
    assert junk_reason('https://x.org/a/logo.png')
    assert junk_reason('https://x.org/a/diagram.svg')
    assert not junk_reason('https://x.org/files/bgcolor-study.jpg')
    assert not junk_reason('https://x.org/files/lexicon.png')


def test_transparency_flattens_to_white():
    img = Image.open(io.BytesIO(to_jpeg(Image.open(io.BytesIO(_png(10, 10))))))
    assert img.getpixel((5, 5))[0] > 240 and img.getpixel((5, 5))[1] > 240


def test_la_mode_converts():
    to_jpeg(Image.new('LA', (4, 4)))


class FakeFetcher:
    def __init__(self, pages=None, images=None):
        self.pages, self.images = pages or {}, images or {}

    def get_page(self, url):
        if url not in self.pages:
            raise FetchError('404 Not Found')
        return PageResponse(url=url, final_url=url, status=200, content_type='text/html',
                            text=self.pages[url])

    def get_image(self, url):
        if url not in self.images:
            raise FetchError('404 Not Found')
        return self.images[url], 'image/png'


def test_process_images_statuses():
    f = FakeFetcher(images={'https://x.org/big.png': _png(400, 300),
                            'https://x.org/tiny.png': _png(10, 10)})
    refs = [ImageRef('https://x.org/big.png', alt='Big'), ImageRef('https://x.org/tiny.png'),
            ImageRef('https://x.org/logo.png'), ImageRef('https://x.org/gone.png')]
    res = process_images(refs, f)
    assert [r.status for r in res] == ['saved', 'skipped', 'skipped', 'failed']
    assert res[0].filename == '01_big_400x300.jpg'
    keep = process_images(refs[:1], f, keep_original=True)
    assert keep[0].filename.endswith('.png')


def test_image_budget_stops_saving():
    f = FakeFetcher(images={'https://x.org/a.png': _png(400, 300), 'https://x.org/b.png': _png(400, 300)})
    calls = []
    res = process_images([ImageRef('https://x.org/a.png'), ImageRef('https://x.org/b.png')], f,
                         budget=lambda n: (calls.append(n) or len(calls) == 1))
    assert [r.status for r in res] == ['saved', 'skipped']


# ------------------------------------------------------------------- batch

def _read_csv(zf, name):
    return list(csv.DictReader(io.StringIO(zf.read(name).decode('utf-8-sig'))))


def test_batch_text_and_images(html, tmp_path):
    base = 'https://www.cuimc.columbia.edu'
    f = FakeFetcher(
        pages={PAGE_URL: html, base + '/about': '<main><h1>About</h1><p>Hi</p></main>'},
        images={base + '/files/heart-1600.webp': _png(800, 600),
                base + '/files/lazy-photo.jpg': _png(300, 200),
                base + '/files/bgcolor-study.jpg': _png(50, 50)},
    )
    urls = [PAGE_URL, base + '/about', base + '/missing']
    progress = []
    result = run_batch(urls, RunOptions(formats=('docx', 'html', 'md')), fetcher=f,
                       on_progress=lambda d, t, o: progress.append((d, t)), out_dir=tmp_path)
    assert len(progress) == 3 and progress[-1] == (3, 3)
    assert len(result.ok) == 2 and len(result.failed) == 1

    with zipfile.ZipFile(result.zip_path) as zf:
        names = set(zf.namelist())
        assert '01_patient-care-cardiology/patient-care-cardiology.docx' in names
        assert '01_patient-care-cardiology/patient-care-cardiology.md' in names
        assert '01_patient-care-cardiology/images/01_heart-1600_800x600.jpg' in names
        assert '02_about/about.html' in names
        inv = _read_csv(zf, '_inventory.csv')
        assert [r['status'] for r in inv] == ['ok', 'ok', 'failed']
        assert inv[0]['meta_description'] == 'Heart care at CUIMC.'
        assert inv[0]['images_saved'] == '2' and inv[0]['images_missing_alt'] == '1'
        assert '404' in inv[2]['error']
        imgs = _read_csv(zf, '_images.csv')
        by_status = {r['image_url'].rsplit('/', 1)[1]: r['status'] for r in imgs}
        assert by_status == {'heart-1600.webp': 'saved', 'lazy-photo.jpg': 'saved',
                             'phone.png': 'skipped', 'bgcolor-study.jpg': 'skipped'}
        assert next(r for r in imgs if r['status'] == 'saved')['alt'] == 'A heart model'


def test_batch_text_only_is_flat(tmp_path):
    f = FakeFetcher(pages={'https://x.org/a': '<p>A</p>'})
    result = run_batch(['https://x.org/a'], RunOptions(images=False, formats=('docx',)),
                       fetcher=f, out_dir=tmp_path)
    with zipfile.ZipFile(result.zip_path) as zf:
        assert set(zf.namelist()) == {'01_a.docx', '_inventory.csv'}


# ------------------------------------------------------------------ inputs

def test_parse_pasted():
    text = 'https://x.org/a\nhttps://x.org/a/\nwww.x.org/b, https://x.org/c).\n\nnot a url'
    assert inputs.parse_pasted(text) == ['https://x.org/a', 'https://www.x.org/b', 'https://x.org/c']


SF_CSV = (
    '"Address","Content Type","Status Code","Status","Indexability"\n'
    '"https://x.org/","text/html; charset=UTF-8","200","OK","Indexable"\n'
    '"https://x.org/a","text/html; charset=UTF-8","200","OK","Non-Indexable"\n'
    '"https://x.org/old","text/html","301","Moved","Non-Indexable"\n'
    '"https://x.org/f.pdf","application/pdf","200","OK","Indexable"\n'
)


def test_screaming_frog_csv():
    table = inputs.read_crawl_file('internal_html.csv', SF_CSV.encode())
    assert table.is_screaming_frog and table.url_column == 'Address'
    urls, notes = inputs.crawl_urls(table)
    assert urls == ['https://x.org/', 'https://x.org/a']
    assert any('non-200' in n for n in notes) and any('non-HTML' in n for n in notes)
    urls, _ = inputs.crawl_urls(table, only_indexable=True)
    assert urls == ['https://x.org/']


def test_screaming_frog_legacy_title_row():
    table = inputs.read_crawl_file('internal_html.csv', ('"Internal - HTML"\n' + SF_CSV).encode())
    assert table.url_column == 'Address'


def test_crawl_xlsx_and_generic_inventory(tmp_path):
    import pandas as pd
    path = tmp_path / 'inv.xlsx'
    pd.DataFrame({'Page Title': ['A', 'B'], 'Link to page': ['https://x.org/a', 'https://x.org/b']}) \
        .to_excel(path, index=False)
    table = inputs.read_crawl_file('inv.xlsx', path.read_bytes())
    assert table.url_column == 'Link to page' and not table.is_screaming_frog
    assert inputs.crawl_urls(table)[0] == ['https://x.org/a', 'https://x.org/b']


def test_sitemap_parsing():
    urls, children = inputs.parse_sitemap(
        '<urlset><url><loc> https://x.org/a?b=1&amp;c=2 </loc></url></urlset>')
    assert urls == ['https://x.org/a?b=1&c=2'] and children == []
    urls, children = inputs.parse_sitemap(
        '<sitemapindex><sitemap><loc>https://x.org/s1.xml</loc></sitemap></sitemapindex>')
    assert urls == [] and children == ['https://x.org/s1.xml']


def test_filter_urls():
    kept, skipped = inputs.filter_urls(
        ['https://x.org/news/a', 'https://x.org/news/b.pdf', 'https://x.org/blog/c',
         'https://x.org/news/archive/d'],
        include='/news/', exclude='/archive/')
    assert kept == ['https://x.org/news/a']
    assert [r for _, r in skipped] == ['not an HTML page', 'not in include paths', 'matched exclude paths']


# ------------------------------------------------------------------ safety

def test_url_guard():
    with pytest.raises(FetchError):
        check_url_allowed('ftp://x.org/a', domains=[])
    with pytest.raises(FetchError):
        check_url_allowed('http://127.0.0.1/', domains=[])
    with pytest.raises(FetchError):
        check_url_allowed('http://169.254.169.254/latest/meta-data', domains=[])
    with pytest.raises(FetchError):
        check_url_allowed('https://evil.org/', domains=['columbia.edu'], resolve=False)
    check_url_allowed('https://www.cuimc.columbia.edu/', domains=['columbia.edu'], resolve=False)
    with pytest.raises(FetchError):
        check_url_allowed('https://notcolumbia.edu/', domains=['columbia.edu'], resolve=False)


class _RedirectSession:
    """Fake requests session: serves canned responses by URL."""
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, **kwargs):
        import requests
        assert kwargs.get('allow_redirects') is False
        self.calls.append(url)
        status, headers, body = self.routes[url]
        r = requests.Response()
        r.status_code, r.url, r.raw = status, url, io.BytesIO(body)
        r.headers.update(headers)
        return r


# Public IP literals need no DNS, so these run offline.
PUB = 'http://93.184.215.14'


def test_redirect_into_private_address_is_blocked():
    from extractor.fetch import Fetcher
    sess = _RedirectSession({PUB + '/a': (302, {'Location': 'http://169.254.169.254/latest/'}, b'')})
    with pytest.raises(FetchError, match='non-public'):
        Fetcher(session=sess).get_page(PUB + '/a')
    assert sess.calls == [PUB + '/a']  # never requested the private hop


def test_redirects_are_followed_and_checked_per_hop():
    from extractor.fetch import Fetcher
    sess = _RedirectSession({
        PUB + '/a': (301, {'Location': '/b'}, b''),
        PUB + '/b': (200, {'Content-Type': 'text/html'}, '<p>café</p>'.encode('utf-8')),
    })
    resp = Fetcher(session=sess).get_page(PUB + '/a')
    assert resp.final_url == PUB + '/b' and 'café' in resp.text


def test_redirect_loop_gives_up():
    from extractor.fetch import Fetcher
    sess = _RedirectSession({PUB + '/a': (302, {'Location': PUB + '/a'}, b'')})
    with pytest.raises(FetchError, match='redirects'):
        Fetcher(session=sess).get_page(PUB + '/a')


def test_decode_body_without_charset():
    from extractor.fetch import decode_body
    import requests
    r = requests.Response()
    r.headers['Content-Type'] = 'text/html'
    assert decode_body('café'.encode('utf-8'), r) == 'café'
    assert decode_body('café'.encode('cp1252'), r) == 'café'
    assert decode_body(b'<meta charset="iso-8859-1"><p>caf\xe9', r).endswith('café')


def test_unsafe_link_schemes_dropped():
    p = parse_page('<p><a href="java\tscript:alert(1)">a</a> <a href=" JAVASCRIPT:x">b</a> '
                   '<a href="data:text/html,x">c</a> <a href="mailto:a@b.org">d</a></p>',
                   'https://x.org/')
    hrefs = [r['href'] for r in p.chunks[0]['runs'] if r['href']]
    assert hrefs == ['mailto:a@b.org']


def test_csv_formula_injection_neutralised(tmp_path):
    f = FakeFetcher(pages={'https://x.org/a': '<title>=HYPERLINK("http://evil")</title><p>x</p>'})
    result = run_batch(['https://x.org/a'], RunOptions(images=False, formats=('md',)),
                       fetcher=f, out_dir=tmp_path)
    with zipfile.ZipFile(result.zip_path) as zf:
        row = _read_csv(zf, '_inventory.csv')[0]
    assert row['title_tag'].startswith("'=")


def test_decompression_bomb_rejected(monkeypatch):
    import extractor.images as images_mod
    monkeypatch.setattr(images_mod, 'MAX_PIXELS', 100)
    f = FakeFetcher(images={'https://x.org/big.png': _png(400, 300)})
    res = process_images([ImageRef('https://x.org/big.png')], f)
    assert res[0].status == 'failed' and 'too many pixels' in res[0].reason


def test_connect_time_guard_blocks_private_peer():
    from extractor.fetch import Fetcher
    # Skips the DNS pre-check to simulate rebinding: only the socket guard is left.
    import extractor.fetch as fetch_mod
    import socket
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    f = Fetcher()
    orig = fetch_mod.check_url_allowed
    fetch_mod.check_url_allowed = lambda *a, **k: None
    try:
        with pytest.raises(FetchError, match='non-public'):
            f.get_page(f'http://127.0.0.1:{port}/')
        listener.settimeout(0.5)
        conn, _ = listener.accept()   # the TCP connect happened...
        conn.settimeout(0.5)
        assert conn.recv(100) == b''  # ...but no request bytes were ever sent
        conn.close()
    finally:
        fetch_mod.check_url_allowed = orig
        listener.close()
