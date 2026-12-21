---
title: Text And Image Extractor
emoji: 🚀
colorFrom: red
colorTo: red
sdk: docker
app_port: 8501
tags:
- streamlit
pinned: false
short_description: Bulk-extract page text and images to Word, HTML and Markdown
license: apache-2.0
---

# CUIMC Web Extractor

Pulls the main content of web pages (text and images) into files you can edit
and migrate: Word, HTML and Markdown, with images saved alongside. It is built
for content audits and site migrations, where you feed it a Screaming Frog crawl
or a content inventory and get one tidy ZIP back.

## Using it

**Single page:** paste a URL and pick the formats. You get a download button for
each file, a ZIP of everything, and a preview of the images with their alt text.

**Bulk / crawl export:** choose where the URLs come from:

- **Paste a list:** one per line (spreadsheet columns paste fine too).
- **Crawl export:** in Screaming Frog, go to *Internal → HTML → Export* and upload the
  CSV or XLSX. Status, content-type and indexability columns are used as filters.
  Any CSV/XLSX with a column of URLs works (the column is detected and can be changed).
- **Sitemap URL:** sitemap indexes are followed.

Narrow the list with *Only paths containing* and *Skip paths containing*, then run it.

### What's in the bulk ZIP

```
01_research-labs-smith-lab/
    research-labs-smith-lab.docx
    research-labs-smith-lab.html
    research-labs-smith-lab.md
    images/01_lab-photo_1600x900.jpg
02_about/...
_inventory.csv   one row per page: status, title, H1, <title>, meta description,
                 canonical, robots, word count, images found/saved/missing alt, errors
_images.csv      one row per image: page, file, source URL, alt, caption, size,
                 and why any image was skipped
```

Text-only runs put the files flat, without per-page folders.

### Settings worth knowing

- **Take images from:** *Main content only* (default) skips header, footer and nav images.
- **Content area CSS selector:** use this when a site's `<main>` holds sidebars or promos,
  e.g. `.region-content`.
- **Keep original image formats:** off converts everything to JPG (transparency goes
  onto white).
- **Simultaneous requests per site:** default 3. Lower it if a site starts returning 429s.

## Configuration (environment variables / Space secrets)

| Variable | Default | Purpose |
|---|---|---|
| `APP_PASSWORD` | unset | If set, the app asks for this password before anything else. |
| `ALLOWED_DOMAINS` | unset | Comma list, e.g. `columbia.edu,nyp.org`. Restricts fetching to those domains and subdomains. |
| `MAX_URLS_PER_RUN` | 500 | Cap on pages per bulk run. |
| `MAX_RUN_IMAGE_MB` | 1500 | Total image bytes per run before images stop being saved. |
| `MAX_IMAGE_MB` | 25 | Largest single image fetched. |

Requests to private, loopback and link-local addresses are always refused.

## Development

```
pip install -r requirements-dev.txt
python -m pytest tests/
python tests/test_naming.py
streamlit run streamlit_app.py
```

The engine lives in `extractor/` and has no Streamlit imports: `fetch` (HTTP, limits,
URL guard), `parse` (HTML → content, metadata, image refs), `images` (download, filter,
convert), `exporters` (docx/html/md), `inputs` (pasted lists, crawl files, sitemaps),
`batch` (runs a list into a ZIP on disk). `streamlit_app.py` is UI only.

## Deploying

The app runs as the Hugging Face Space `bagelsnfox/Text-and-Image-Extractor` (Docker).
There is no HF git remote, so upload the files directly:

```
hf upload bagelsnfox/Text-and-Image-Extractor . --type space \
  --include "Dockerfile" --include "requirements.txt" --include "README.md" \
  --include "streamlit_app.py" --include "naming.py" --include "extractor/*.py"
```
