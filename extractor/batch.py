"""Run an extraction over a list of URLs and write one ZIP to disk.

Pages are fetched in worker threads; the ZIP is written only from the calling
thread, as each page finishes, so memory holds roughly one page at a time.
"""
import csv
import io
import os
import tempfile
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from naming import dedupe_slugs, url_slug

from .exporters import create_html, create_markdown, create_word_doc
from .fetch import Fetcher
from .images import process_images
from .parse import parse_page

FORMATS = {
    'docx': create_word_doc,
    'html': create_html,
    'md': create_markdown,
}

MAX_RUN_IMAGE_BYTES = int(os.environ.get('MAX_RUN_IMAGE_MB', '1500')) * 1024 * 1024

INVENTORY_FIELDS = ['index', 'name', 'url', 'final_url', 'status', 'error', 'title', 'h1',
                    'title_tag', 'meta_description', 'canonical', 'meta_robots',
                    'word_count', 'images_found', 'images_saved', 'images_missing_alt',
                    'warnings']
IMAGE_FIELDS = ['page_index', 'page_url', 'file', 'image_url', 'alt', 'caption',
                'width', 'height', 'status', 'reason']


@dataclass
class RunOptions:
    text: bool = True
    images: bool = True
    formats: tuple = ('docx', 'html')
    min_w: int = 200
    min_h: int = 150
    keep_original: bool = False
    image_scope: str = 'content'      # 'content' or 'page'
    content_selector: str = ''
    per_domain: int = 3
    workers: int = 6


@dataclass
class PageOutcome:
    index: int
    url: str
    name: str
    status: str = 'ok'
    error: str = ''
    final_url: str = ''
    page: object = None
    files: list = field(default_factory=list)     # [(path_in_zip, bytes)]
    images: list = field(default_factory=list)    # ImageResult


@dataclass
class BatchResult:
    zip_path: str
    outcomes: list
    inventory: list
    image_rows: list

    @property
    def ok(self):
        return [o for o in self.outcomes if o.status == 'ok']

    @property
    def failed(self):
        return [o for o in self.outcomes if o.status != 'ok']

    @property
    def images_saved(self):
        return sum(1 for r in self.image_rows if r['status'] == 'saved')


class _Budget:
    def __init__(self, limit):
        self.limit, self.used, self.lock = limit, 0, threading.Lock()

    def __call__(self, n):
        with self.lock:
            if self.used + n > self.limit:
                return False
            self.used += n
            return True


def page_names(urls):
    """Folder/file stems: input-order index + URL slug, unique within the run."""
    pad = max(2, len(str(len(urls))))
    slugs = dedupe_slugs([url_slug(u) for u in urls])
    return [f"{i + 1:0{pad}d}_{s}" for i, s in enumerate(slugs)], slugs


def process_page(index, url, name, slug, fetcher, opts, budget, foldered):
    out = PageOutcome(index=index, url=url, name=name)
    try:
        resp = fetcher.get_page(url)
        out.final_url = resp.final_url
        page = parse_page(resp.text, url, final_url=resp.final_url,
                          content_selector=opts.content_selector or None,
                          image_scope=opts.image_scope)
        out.page = page
    except Exception as e:
        out.status, out.error = 'failed', str(e)[:300] or type(e).__name__
        return out

    prefix = f"{name}/" if foldered else ''
    stem = slug if foldered else name
    if opts.text:
        for fmt in opts.formats:
            try:
                out.files.append((f"{prefix}{stem}.{fmt}", FORMATS[fmt](page, source_url=url)))
            except Exception as e:
                page.warnings.append(f"{fmt} export failed: {e}")
    if opts.images and page.images:
        try:
            out.images = process_images(page.images, fetcher, opts.min_w, opts.min_h,
                                        keep_original=opts.keep_original, budget=budget)
        except Exception as e:  # never let one page's images sink the run
            page.warnings.append(f"image extraction failed: {e}"[:300])
            out.images = []
        for img in out.images:
            if img.status == 'saved':
                img.filename = f"{prefix}images/{img.filename}"
                out.files.append((img.filename, img.data))
                img.data = b''
    return out


def _csv_safe(value):
    """Stop spreadsheet apps treating scraped text as a formula: a page title
    like '=HYPERLINK(...)' would otherwise run when the CSV is opened."""
    if isinstance(value, str) and value[:1] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + value
    return value


def _csv_bytes(fields, rows):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction='ignore')
    writer.writeheader()
    writer.writerows({k: _csv_safe(v) for k, v in row.items()} for row in rows)
    # BOM so Excel opens accented titles correctly.
    return buf.getvalue().encode('utf-8-sig')


def _inventory_row(o):
    row = {'index': o.index + 1, 'name': o.name, 'url': o.url, 'final_url': o.final_url,
           'status': o.status, 'error': o.error}
    if o.page is not None:
        p = o.page
        row.update(title=p.title, h1=p.meta.get('h1', ''), title_tag=p.meta.get('title_tag', ''),
                   meta_description=p.meta.get('meta_description', ''),
                   canonical=p.meta.get('canonical', ''), meta_robots=p.meta.get('meta_robots', ''),
                   word_count=p.word_count, images_found=len(p.images),
                   images_saved=sum(1 for i in o.images if i.status == 'saved'),
                   images_missing_alt=sum(1 for i in o.images if i.status == 'saved' and not i.alt),
                   warnings='; '.join(p.warnings))
    return row


def run_batch(urls, opts=None, fetcher=None, on_progress=None, out_dir=None):
    """Extract every URL into a ZIP on disk. on_progress(done, total, outcome)
    is called from this thread after each page."""
    opts = opts or RunOptions()
    fetcher = fetcher or Fetcher(per_domain=opts.per_domain)
    budget = _Budget(MAX_RUN_IMAGE_BYTES)
    names, slugs = page_names(urls)
    # One folder per page when images come along; flat files otherwise.
    foldered = opts.images

    fd, zip_path = tempfile.mkstemp(prefix='cuimc-extract-', suffix='.zip', dir=out_dir)
    os.close(fd)
    outcomes = []
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        with ThreadPoolExecutor(max_workers=max(1, opts.workers)) as pool:
            futures = [pool.submit(process_page, i, u, names[i], slugs[i], fetcher,
                                   opts, budget, foldered)
                       for i, u in enumerate(urls)]
            for done, fut in enumerate(as_completed(futures), start=1):
                o = fut.result()
                for path, data in o.files:
                    # Images are already compressed; deflating them wastes CPU.
                    ctype = zipfile.ZIP_STORED if '/images/' in f"/{path}" else zipfile.ZIP_DEFLATED
                    zf.writestr(path, data, compress_type=ctype)
                o.files = [(path, None) for path, _ in o.files]
                outcomes.append(o)
                if on_progress:
                    on_progress(done, len(urls), o)

        outcomes.sort(key=lambda o: o.index)
        inventory = [_inventory_row(o) for o in outcomes]
        image_rows = [
            {'page_index': o.index + 1, 'page_url': o.url, 'file': i.filename,
             'image_url': i.url, 'alt': i.alt, 'caption': i.caption, 'width': i.width or '',
             'height': i.height or '', 'status': i.status, 'reason': i.reason}
            for o in outcomes for i in o.images
        ]
        zf.writestr('_inventory.csv', _csv_bytes(INVENTORY_FIELDS, inventory))
        if opts.images:
            zf.writestr('_images.csv', _csv_bytes(IMAGE_FIELDS, image_rows))

    return BatchResult(zip_path=zip_path, outcomes=outcomes, inventory=inventory,
                       image_rows=image_rows)
