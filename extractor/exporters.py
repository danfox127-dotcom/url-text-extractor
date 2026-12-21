"""Render a ParsedPage as Word, HTML or Markdown. Each returns bytes."""
import html as htmllib
import re
from datetime import datetime
from io import BytesIO

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

from .parse import runs_text

_HEADING_RE = re.compile(r'^h([1-6])$')


def _stamp(source_url, when=None):
    when = when or datetime.now()
    return f"Source: {source_url} \u2014 extracted {when:%Y-%m-%d}"


def _heading_level(tag):
    m = _HEADING_RE.match(tag or '')
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------------- Word

def _add_hyperlink(paragraph, text, url, bold=False, italic=False):
    r_id = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
    link = OxmlElement('w:hyperlink')
    link.set(qn('r:id'), r_id)
    run = OxmlElement('w:r')
    rpr = OxmlElement('w:rPr')
    # Child order matters to Word: b, i, color, u.
    if bold:
        rpr.append(OxmlElement('w:b'))
    if italic:
        rpr.append(OxmlElement('w:i'))
    color = OxmlElement('w:color')
    color.set(qn('w:val'), '0563C1')
    rpr.append(color)
    u = OxmlElement('w:u')
    u.set(qn('w:val'), 'single')
    rpr.append(u)
    run.append(rpr)
    t = OxmlElement('w:t')
    t.text = text
    t.set(qn('xml:space'), 'preserve')
    run.append(t)
    link.append(run)
    paragraph._p.append(link)


def _add_runs(paragraph, runs):
    for r in runs:
        if r['text'] == '\n':
            paragraph.add_run().add_break()
        elif r['href']:
            _add_hyperlink(paragraph, r['text'], r['href'], r['bold'], r['italic'])
        else:
            run = paragraph.add_run(r['text'])
            run.bold = r['bold'] or None
            run.italic = r['italic'] or None


def _list_style(doc, chunk):
    level = chunk.get('level', 0)
    if chunk.get('list') == 'ol':
        return None
    name = 'List Bullet' if level == 0 else f'List Bullet {level + 1}'
    return name if name in doc.styles else 'List Bullet'


def create_word_doc(page, source_url=None):
    doc = Document()
    doc.add_heading(page.title, 0)

    if source_url:
        stamp = doc.add_paragraph()
        run = stamp.add_run(_stamp(source_url))
        run.italic = True
        run.font.size = Pt(8)
        run.font.color.rgb = RGBColor(0x66, 0x66, 0x66)

    for chunk in page.chunks:
        tag = chunk['tag']
        level = _heading_level(tag)
        if level:
            doc.add_heading(runs_text(chunk['runs']).replace('\n', ' ').strip(), level)
            continue

        if tag == 'table':
            rows = chunk['rows']
            table = doc.add_table(rows=len(rows), cols=len(rows[0]))
            table.style = 'Table Grid'
            for i, row in enumerate(rows):
                for j, text in enumerate(row):
                    cell = table.cell(i, j)
                    cell.text = text
                    if i == 0 and chunk.get('header'):
                        for p in cell.paragraphs:
                            for r in p.runs:
                                r.bold = True
            doc.add_paragraph()
            continue

        if tag == 'li':
            style = _list_style(doc, chunk)
            if style:
                p = doc.add_paragraph(style=style)
            else:
                # Numbered lists get literal numbers: Word's own numbering
                # runs on across separate lists, so a second list would
                # start at 4 instead of 1.
                p = doc.add_paragraph(style='List Paragraph')
                p.paragraph_format.left_indent = Pt(18 + 18 * chunk.get('level', 0))
                p.paragraph_format.first_line_indent = Pt(-18)
                p.add_run(f"{chunk.get('number') or 1}.\t")
            _add_runs(p, chunk['runs'])
            continue

        style = {'blockquote': 'Intense Quote', 'figcaption': 'Caption'}.get(tag)
        p = doc.add_paragraph(style=style) if style else doc.add_paragraph()
        _add_runs(p, chunk['runs'])

    bio = BytesIO()
    doc.save(bio)
    return bio.getvalue()


# ---------------------------------------------------------------------- HTML

def _group_links(runs):
    """Split runs into (href, runs) groups so one link spanning several styles
    ('our <em>contact</em> page') becomes one anchor, not three."""
    groups = []
    for r in runs:
        href = r['href'] if r['text'] != '\n' else None
        if groups and groups[-1][0] == href and href:
            groups[-1][1].append(r)
        else:
            groups.append((href, [r]))
    return groups


def _html_runs(runs):
    out = []
    for href, group in _group_links(runs):
        inner = []
        for r in group:
            if r['text'] == '\n':
                inner.append('<br>')
                continue
            s = htmllib.escape(r['text'])
            if r['italic']:
                s = f"<em>{s}</em>"
            if r['bold']:
                s = f"<strong>{s}</strong>"
            inner.append(s)
        s = ''.join(inner)
        out.append(f'<a href="{htmllib.escape(href)}">{s}</a>' if href else s)
    return ''.join(out)


def create_html(page, source_url=None):
    e = htmllib.escape
    parts = ['<!doctype html>', f'<html lang="{e(page.meta.get("lang") or "en")}">', '<head>',
             '<meta charset="utf-8">', f'<title>{e(page.title)}</title>',
             '<style>body{font-family:system-ui,sans-serif;max-width:48rem;margin:2rem auto;'
             'line-height:1.5;padding:0 1rem}.source-stamp{font-size:.8em;color:#666;font-style:italic}'
             'table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:.3em .6em;'
             'vertical-align:top}</style>',
             '</head>', '<body>', f'<h1>{e(page.title)}</h1>']
    if source_url:
        u = e(source_url)
        parts.append(f'<p class="source-stamp">Source: <a href="{u}">{u}</a> '
                     f'&mdash; extracted {datetime.now():%Y-%m-%d}</p>')

    stack = []  # open lists as (type, list_id); each has an <li> still open

    def close_lists(to_depth=0):
        while len(stack) > to_depth:
            parts.append(f'</li></{stack.pop()[0]}>')

    for chunk in page.chunks:
        tag = chunk['tag']
        if tag == 'li':
            depth = chunk.get('level', 0) + 1
            kind = chunk.get('list', 'ul')
            key = (kind, chunk.get('list_id'))
            close_lists(depth)
            if len(stack) == depth and stack[-1] != key:
                close_lists(depth - 1)
            if len(stack) == depth:
                parts.append('</li>')
            while len(stack) < depth:
                start = chunk.get('number')
                attr = f' start="{start}"' if kind == 'ol' and start and start != 1 else ''
                parts.append(f'<{kind}{attr}>')
                stack.append(key)
            parts.append(f"<li>{_html_runs(chunk['runs'])}")
            continue
        close_lists()

        level = _heading_level(tag)
        if level:
            parts.append(f"<h{level}>{_html_runs(chunk['runs'])}</h{level}>")
        elif tag == 'table':
            parts.append('<table>')
            for i, row in enumerate(chunk['rows']):
                cell = 'th' if i == 0 and chunk.get('header') else 'td'
                parts.append('<tr>' + ''.join(f'<{cell}>{e(c)}</{cell}>' for c in row) + '</tr>')
            parts.append('</table>')
        elif tag == 'blockquote':
            parts.append(f"<blockquote>{_html_runs(chunk['runs'])}</blockquote>")
        elif tag == 'figcaption':
            parts.append(f"<p><em>{_html_runs(chunk['runs'])}</em></p>")
        else:
            parts.append(f"<p>{_html_runs(chunk['runs'])}</p>")
    close_lists()
    parts.append('</body></html>')
    return '\n'.join(parts).encode('utf-8')


# ------------------------------------------------------------------ Markdown

_MD_ESCAPE_RE = re.compile(r'([\\`*_\[\]<>])')


def _md_escape(text):
    return _MD_ESCAPE_RE.sub(r'\\\1', text)


def _md_styled(r):
    text = r['text']
    lead = text[:len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()):]
    core = _md_escape(text.strip())
    if core:
        if r['italic']:
            core = f"*{core}*"
        if r['bold']:
            core = f"**{core}**"
    return lead + core + trail


def _md_runs(runs):
    out = []
    for href, group in _group_links(runs):
        if not href:
            out.extend('  \n' if r['text'] == '\n' else _md_styled(r) for r in group)
            continue
        text = ''.join(_md_styled(r) for r in group)
        lead = text[:len(text) - len(text.lstrip())]
        trail = text[len(text.rstrip()):]
        target = href.replace(')', '%29').replace(' ', '%20')
        out.append(f"{lead}[{text.strip()}]({target}){trail}")
    return ''.join(out)


def create_markdown(page, source_url=None):
    lines = [f"# {page.title}", '']
    if source_url:
        lines += [f"*{_stamp(source_url)}*", '']
    prev_list = None
    for chunk in page.chunks:
        tag = chunk['tag']
        if tag != 'li' and prev_list is not None:
            lines.append('')
        elif tag == 'li' and chunk.get('level', 0) == 0 and prev_list not in (None, chunk.get('list_id')):
            # Markdown merges back-to-back lists; a comment keeps them apart.
            lines += ['', '<!-- -->', '']
        if tag == 'li':
            if chunk.get('level', 0) == 0:
                prev_list = chunk.get('list_id')
        else:
            prev_list = None
        level = _heading_level(tag)
        if level:
            lines += [f"{'#' * level} {_md_runs(chunk['runs']).replace(chr(10), ' ')}", '']
        elif tag == 'li':
            indent = '    ' * chunk.get('level', 0)
            marker = f"{chunk.get('number') or 1}." if chunk.get('list') == 'ol' else '-'
            body = _md_runs(chunk['runs']).replace('\n', '\n' + indent + '  ')
            lines.append(f"{indent}{marker} {body}")
        elif tag == 'table':
            rows = [[c.replace('|', '\\|').replace('\n', ' ') for c in row] for row in chunk['rows']]
            lines.append('| ' + ' | '.join(rows[0]) + ' |')
            lines.append('|' + '---|' * len(rows[0]))
            for row in rows[1:]:
                lines.append('| ' + ' | '.join(row) + ' |')
            lines.append('')
        elif tag == 'blockquote':
            lines += ['> ' + _md_runs(chunk['runs']).replace('\n', '\n> '), '']
        elif tag == 'figcaption':
            lines += [f"*{_md_runs(chunk['runs']).strip()}*", '']
        else:
            lines += [_md_runs(chunk['runs']), '']
    return ('\n'.join(lines).rstrip() + '\n').encode('utf-8')
