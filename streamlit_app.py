"""CUIMC Web Extractor — Streamlit UI. All extraction logic lives in extractor/."""
import glob
import hmac
import os
import tempfile
import time
import zipfile

import pandas as pd
import streamlit as st

from extractor import inputs
from extractor.batch import RunOptions, run_batch
from extractor.fetch import Fetcher
from naming import batch_zip_name, url_slug

st.set_page_config(page_title="CUIMC Web Extractor", page_icon="🩺", layout="wide")

FORMAT_LABELS = {'docx': 'Word (.docx)', 'html': 'HTML', 'md': 'Markdown'}
MIME = {
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'html': 'text/html', 'md': 'text/markdown', 'zip': 'application/zip',
}
ZIP_TTL_SECONDS = 6 * 3600


# ----------------------------------------------------------------- plumbing

def apply_custom_style():
    st.markdown("""
        <style>
        .stApp { background-color: #f8f9fa; }
        h1 { color: #1C3F60 !important; font-family: 'Helvetica Neue', Arial, sans-serif; font-weight: 700; }
        .stButton > button { background-color: #1C3F60; color: white; border-radius: 5px; border: none; font-weight: bold; }
        .stButton > button:hover { background-color: #2a5a8a; color: white; }
        [data-testid="stMetricValue"] { color: #1C3F60; font-weight: bold; }
        </style>
    """, unsafe_allow_html=True)


def require_password():
    """If APP_PASSWORD is set (an HF Space secret), gate the whole app."""
    expected = os.environ.get('APP_PASSWORD')
    if not expected or st.session_state.get('authed'):
        return
    st.title("🩺 CUIMC Web Extractor")
    pw = st.text_input("Password", type="password")
    if pw:
        if hmac.compare_digest(pw, expected):
            st.session_state.authed = True
            st.rerun()
        st.error("Incorrect password.")
    st.stop()


def sweep_old_zips():
    """Runs leave ZIPs in the temp dir; drop any older than the TTL."""
    cutoff = time.time() - ZIP_TTL_SECONDS
    for path in glob.glob(os.path.join(tempfile.gettempdir(), 'cuimc-extract-*.zip')):
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


def replace_result(key, value):
    old = st.session_state.get(key)
    if old and old.get('zip_path') and os.path.exists(old['zip_path']):
        try:
            os.remove(old['zip_path'])
        except OSError:
            pass
    st.session_state[key] = value


def init_state():
    defaults = {'history': [], 'total_converted': 0, 'single': None, 'bulk': None,
                'sitemap_urls': []}
    for k, v in defaults.items():
        st.session_state.setdefault(k, v)


def record(outcomes):
    for o in outcomes:
        if o.status == 'ok':
            st.session_state.total_converted += 1
            if o.page.title not in st.session_state.history:
                st.session_state.history.append(o.page.title)


def options_form(key, bulk):
    """Shared 'what to export' controls. Returns RunOptions."""
    c1, c2 = st.columns([2, 1])
    with c1:
        formats = st.multiselect("Text formats", list(FORMAT_LABELS), default=['docx', 'html'],
                                 format_func=FORMAT_LABELS.get, key=f"{key}_formats")
    with c2:
        want_images = st.checkbox("Include images", value=True, key=f"{key}_images")

    with st.expander("⚙️ Image and content settings"):
        a, b = st.columns(2)
        with a:
            min_w = st.number_input("Minimum image width (px)", value=200, step=50, min_value=0, key=f"{key}_w")
            scope = st.radio("Take images from", ['content', 'page'], horizontal=True, key=f"{key}_scope",
                             format_func={'content': 'Main content only', 'page': 'Whole page'}.get,
                             help="'Main content only' skips header, footer and navigation images.")
            keep_original = st.checkbox("Keep original image formats", value=False, key=f"{key}_orig",
                                        help="Off: every image is converted to JPG.")
        with b:
            min_h = st.number_input("Minimum image height (px)", value=150, step=50, min_value=0, key=f"{key}_h")
            selector = st.text_input("Content area CSS selector (optional)", key=f"{key}_sel",
                                     placeholder="e.g. .region-content or #main-content",
                                     help="Leave blank to use <main>, then <article>, then <body>.")
            per_domain = 3
            if bulk:
                per_domain = st.slider("Simultaneous requests per site", 1, 6, 3, key=f"{key}_pd",
                                       help="Lower this if the site starts returning errors or 429s.")

    return RunOptions(text=bool(formats), images=want_images, formats=tuple(formats),
                      min_w=int(min_w), min_h=int(min_h), keep_original=keep_original,
                      image_scope=scope, content_selector=selector.strip(),
                      per_domain=per_domain, workers=max(per_domain * 2, 2))


def zip_entry(path, name):
    with zipfile.ZipFile(path) as zf:
        return zf.read(name)


def show_failures(outcomes):
    failed = [o for o in outcomes if o.status != 'ok']
    if failed:
        with st.expander(f"❌ {len(failed)} page(s) failed"):
            for o in failed:
                st.write(f"- {o.url} — {o.error}")


# --------------------------------------------------------------------- app

apply_custom_style()
require_password()
init_state()
sweep_old_zips()

st.title("🩺 CUIMC Web Extractor")

with st.sidebar:
    st.header("📊 Dashboard")
    st.metric("Pages processed", st.session_state.total_converted)
    st.divider()
    st.header("📜 Session history")
    for item in reversed(st.session_state.history[-50:]):
        st.write(f"• {item}")
    if st.button("Clear all data"):
        replace_result('single', None)
        replace_result('bulk', None)
        st.session_state.history = []
        st.session_state.total_converted = 0
        st.session_state.sitemap_urls = []
        st.rerun()

tab_single, tab_bulk = st.tabs(["📄 Single page", "📦 Bulk / crawl export"])

# ------------------------------------------------------------- single page
with tab_single:
    url = st.text_input("Page URL", key="single_url", placeholder="https://www.cuimc.columbia.edu/...")
    opts = options_form('single', bulk=False)

    if st.button("Extract page", key="btn_single", type="primary"):
        urls = inputs.parse_pasted(url)
        if not urls:
            st.error("Enter a full URL, e.g. https://www.cuimc.columbia.edu/about")
        elif not (opts.text or opts.images):
            st.error("Choose at least one text format or include images.")
        else:
            with st.spinner("Fetching page, extracting text and images…"):
                result = run_batch(urls[:1], opts, fetcher=Fetcher(per_domain=2))
            o = result.outcomes[0]
            record(result.outcomes)
            if o.status != 'ok':
                replace_result('single', None)
                st.error(f"Could not extract {o.url}: {o.error}")
            else:
                replace_result('single', {
                    'zip_path': result.zip_path, 'slug': url_slug(o.url), 'outcome': o,
                    'images': [i for i in o.images if i.status == 'saved'],
                    'skipped': [i for i in o.images if i.status != 'saved'],
                })

    res = st.session_state.single
    if res:
        o, page = res['outcome'], res['outcome'].page
        st.success(f"✅ **{page.title}** — {page.word_count:,} words, "
                   f"{len(res['images'])} image(s) saved")
        for w in page.warnings:
            st.warning(w)
        files = [path for path, _ in o.files if '/images/' not in f"/{path}"]
        cols = st.columns(max(1, len(files) + 1))
        for col, path in zip(cols, files):
            ext = path.rsplit('.', 1)[-1]
            col.download_button(f"📥 {FORMAT_LABELS.get(ext, ext)}", zip_entry(res['zip_path'], path),
                                file_name=f"{res['slug']}.{ext}", mime=MIME.get(ext), key=f"dl_{ext}")
        with open(res['zip_path'], 'rb') as fh:
            cols[-1].download_button("📦 Everything (ZIP)", fh.read(),
                                     file_name=f"{res['slug']}_full-export.zip", mime=MIME['zip'],
                                     key="dl_single_zip")
        if res['images']:
            st.subheader("Images")
            grid = st.columns(4)
            for n, img in enumerate(res['images'][:16]):
                with grid[n % 4]:
                    st.image(zip_entry(res['zip_path'], img.filename),
                             caption=img.alt or "⚠️ no alt text")
            if len(res['images']) > 16:
                st.caption(f"…and {len(res['images']) - 16} more in the ZIP.")
        if res['skipped']:
            with st.expander(f"{len(res['skipped'])} image(s) skipped or failed"):
                for i in res['skipped']:
                    st.write(f"- {i.url} — {i.reason}")

# -------------------------------------------------------------------- bulk
with tab_bulk:
    source = st.radio("Where are the URLs coming from?",
                      ['paste', 'crawl', 'sitemap'], horizontal=True,
                      format_func={'paste': 'Paste a list',
                                   'crawl': 'Crawl export (Screaming Frog, CSV/XLSX)',
                                   'sitemap': 'Sitemap URL'}.get)
    candidate_urls, notes = [], []

    if source == 'paste':
        candidate_urls = inputs.parse_pasted(st.text_area("URLs (one per line)", height=180))

    elif source == 'crawl':
        st.caption("In Screaming Frog: **Internal → HTML → Export**. A content-inventory "
                   "spreadsheet with a URL column works too.")
        upload = st.file_uploader("Crawl export", type=['csv', 'xlsx', 'xls', 'tsv', 'txt'])
        if upload is not None:
            try:
                table = inputs.read_crawl_file(upload.name, upload.getvalue())
            except Exception as e:
                st.error(f"Could not read {upload.name}: {e}")
                table = None
            if table is not None:
                cols = [str(c) for c in table.df.columns]
                url_col = st.selectbox("URL column", cols, index=cols.index(str(table.url_column)))
                f1, f2, f3 = st.columns(3)
                only_ok = f1.checkbox("Only status 200", value=True)
                only_html = f2.checkbox("Only text/html", value=True)
                only_idx = f3.checkbox("Only indexable", value=False,
                                       disabled=not table.is_screaming_frog)
                candidate_urls, notes = inputs.crawl_urls(
                    table, url_column=table.df.columns[cols.index(url_col)],
                    only_ok=only_ok, only_html=only_html, only_indexable=only_idx)
                st.caption(f"{len(table.df):,} rows in file"
                           + (" (Screaming Frog columns detected)" if table.is_screaming_frog else ""))

    else:
        sm_url = st.text_input("Sitemap URL", placeholder="https://www.example.org/sitemap.xml")
        if st.button("Load sitemap", key="btn_sitemap"):
            fetcher, found, queue, seen = Fetcher(per_domain=2), [], list(inputs.parse_pasted(sm_url)[:1]), set()
            try:
                while queue and len(seen) < 25 and len(found) < inputs.MAX_URLS * 4:
                    sm = queue.pop(0)
                    if sm in seen:
                        continue
                    seen.add(sm)
                    pages, children = inputs.parse_sitemap(fetcher.get_text(sm))
                    found += pages
                    queue += children
                st.session_state.sitemap_urls = inputs.dedupe(found)
                if not found:
                    st.warning("No <loc> entries found in that sitemap.")
            except Exception as e:
                st.error(f"Could not load sitemap: {e}")
        candidate_urls = st.session_state.sitemap_urls
        if candidate_urls:
            st.caption(f"{len(candidate_urls):,} URLs in sitemap.")

    p1, p2, p3 = st.columns([2, 2, 1])
    include = p1.text_input("Only paths containing (comma-separated)", placeholder="/news/, /about/")
    exclude = p2.text_input("Skip paths containing (comma-separated)", placeholder="/tag/, /page/")
    html_only = p3.checkbox("HTML pages only", value=True, help="Skip .pdf, .docx, images, etc.")

    url_list, skipped = inputs.filter_urls(candidate_urls, include, exclude, html_only)
    capped = url_list[inputs.MAX_URLS:]
    url_list = url_list[:inputs.MAX_URLS]

    if candidate_urls:
        msg = f"**{len(url_list):,} page(s) ready.**"
        if skipped or notes:
            msg += f" {len(skipped):,} filtered out" + (f"; {', '.join(notes)} dropped from the crawl file" if notes else '') + '.'
        st.info(msg)
        if capped:
            st.warning(f"Only the first {inputs.MAX_URLS} pages will run; "
                       f"{len(capped):,} more were left out. Use the path filters to split the job.")
        if skipped:
            with st.expander("Filtered-out URLs"):
                st.dataframe(pd.DataFrame(skipped, columns=['url', 'reason']), hide_index=True)

    st.divider()
    bulk_opts = options_form('bulk', bulk=True)

    if st.button("Run bulk export", key="btn_bulk", type="primary", disabled=not url_list):
        if not (bulk_opts.text or bulk_opts.images):
            st.error("Choose at least one text format or include images.")
        else:
            bar = st.progress(0.0, text=f"0/{len(url_list)} pages")
            log = st.empty()
            recent = []

            def on_progress(done, total, o):
                icon = '✅' if o.status == 'ok' else '❌'
                recent.insert(0, f"{icon} {o.url}" + ('' if o.status == 'ok' else f" — {o.error}"))
                bar.progress(done / total, text=f"{done}/{total} pages")
                log.markdown('\n'.join(f"- {line}" for line in recent[:8]))

            result = run_batch(url_list, bulk_opts, on_progress=on_progress)
            log.empty()
            record(result.outcomes)
            replace_result('bulk', {
                'zip_path': result.zip_path, 'name': batch_zip_name(url_list),
                'outcomes': result.outcomes, 'inventory': result.inventory,
                'images_saved': result.images_saved, 'total': len(url_list),
            })

    res = st.session_state.bulk
    if res:
        ok = sum(1 for o in res['outcomes'] if o.status == 'ok')
        if ok:
            st.success(f"✅ {ok} of {res['total']} pages extracted, {res['images_saved']:,} images saved.")
        else:
            st.error("Every page failed — check the URLs are reachable HTML pages.")
        show_failures(res['outcomes'])
        with open(res['zip_path'], 'rb') as fh:
            st.download_button("📥 Download ZIP", fh.read(), file_name=res['name'],
                               mime=MIME['zip'], type="primary", key="dl_bulk")
        st.caption("The ZIP has one folder per page (text files plus an images/ folder), "
                   "_inventory.csv (title, meta description, word count, image counts…) and "
                   "_images.csv (every image with its alt text and caption).")
        with st.expander("Preview inventory"):
            cols = ['index', 'status', 'title', 'url', 'word_count', 'images_saved',
                    'images_missing_alt', 'meta_description', 'error']
            st.dataframe(pd.DataFrame(res['inventory']).reindex(columns=cols), hide_index=True)
