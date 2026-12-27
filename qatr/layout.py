"""The lecture PDF: a designed document, not coloured text.

Structure, in order:

* a cover page with the identity of the lecture (title, date, length, word count);
* a table of contents whose page numbers are real (CSS target-counter);
* one block per section: a coloured bar carrying the section number, its title
  and its time range, then the text with a timecode in the gutter every few
  lines, and the English terms of that section in a side panel;
* a footer with the page number and the bot's name.

Two things decide the section titles:

1. Gemini, when a key is available: one request for the whole lecture returns
   JSON headings with their time ranges. One request per lecture, never per
   piece, so it costs a single call of the free allowance.
2. A rule-based fallback that always works: the lecture is cut at its longest
   pauses, and each section is named after the medical term that dominates it
   (from the curated dictionary) or, when there is none, after its first words.
   The bot must produce the same document shape with no key at all.

Colours: three hues and one grey, all muted, no icons, no decoration that does
not carry information.
"""
from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

log = logging.getLogger("qatr.layout")

# Muted, print-safe warm palette (the bot's own identity): three browns/clays
# and one grey for everything else.
PALETTE = ("#7a3c12", "#a3542a", "#c9752a")

FONT_BODY = '"CairoLocal","Cairo","Noto Naskh Arabic","Noto Sans Arabic","Amiri",serif'
FONT_HEAD = '"CairoLocal","Cairo","Noto Kufi Arabic","Noto Sans Arabic",sans-serif'
FONT_MONO = '"DejaVu Sans Mono","Courier New",monospace'

LATIN_RUN = re.compile(r"[A-Za-z][A-Za-z0-9'\-]*(?:[ ][A-Za-z][A-Za-z0-9'\-]*)*")
AR_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")

SECTION_MIN_S = 300      # never cut a section shorter than five minutes
SECTION_MAX_S = 900      # …nor let one run longer than fifteen
TIMECODE_EVERY = 3       # a gutter timecode every this many paragraphs


@dataclass
class Section:
    start: float
    end: float
    title: str
    text: str
    terms: list[str] = field(default_factory=list)
    children: list["Section"] = field(default_factory=list)


# --------------------------------------------------------------------- helpers

def clock(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    total = int(seconds)
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def ar_num(value: int) -> str:
    return str(value).translate(AR_DIGITS)


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def _inline(text: str, terms: list[str], glosses: dict[str, str], seen: set[str]) -> str:
    """Arabic text with English terms isolated, coloured and, the first time a
    curated term appears, glossed in Arabic."""
    out: list[str] = []
    pos = 0
    lower = text.lower()
    hits: list[tuple[int, int, str]] = []
    for term in terms:
        start = lower.find(term.lower())
        while start != -1:
            hits.append((start, start + len(term), term))
            start = lower.find(term.lower(), start + len(term))
    hits.sort()
    kept: list[tuple[int, int, str]] = []
    last_end = -1
    for start, end, term in hits:
        if start >= last_end:
            kept.append((start, end, term))
            last_end = end
    for start, end, term in kept:
        out.append(_escape(text[pos:start]))
        shown = text[start:end]
        gloss = ""
        if term not in seen and glosses.get(term):
            seen.add(term)
            gloss = f'<span class="gloss">{_escape(glosses[term])}</span>'
        out.append(f'<bdi class="term">{_escape(shown)}</bdi>{gloss}')
        pos = end
    out.append(_escape(text[pos:]))
    return "".join(out)


_TC = re.compile(r"\[\d{1,2}:\d{2}\]")


def _paragraphs(text: str) -> list[str]:
    """One paragraph per timecode marker: the text stays readable, and a page can
    break between two of them (a table row cannot break, which is what made a
    long section disappear)."""
    if _TC.search(text):
        return [p.strip() for p in _TC.split(text) if p.strip()]
    blocks = [b.strip() for b in re.split(r"\n{1,}", text) if b.strip()]
    return blocks or ([text.strip()] if text.strip() else [])


# ------------------------------------------------------------- section planning

_HEADING_PROMPT = """You are given the transcript of an Egyptian medical lecture, split into
timed pieces. Return the lecture's outline as JSON only, no prose:

{"sections": [{"title": "...", "start": <seconds from the start>, "subs": [{"title": "...", "start": <seconds>}]}]}

Rules: 4 to 10 top-level sections; each title is 2-6 words in Egyptian Arabic, taken from what the
lecturer actually says (a topic, not a summary sentence); subtitles only where the lecturer clearly
moves to a new point; start values must be inside the lecture and increasing. No title may be invented
beyond the transcript's own topics."""


def _gemini_outline(cfg, parts: list[tuple[float, float, str]], duration: float):
    """One request for the whole lecture. None when there is no key or it fails."""
    key = getattr(cfg, "gemini_api_key", "") or ""
    if not key:
        return None
    try:
        from google import genai

        client = genai.Client(api_key=key, http_options={"api_version": "v1beta"})
        model = getattr(cfg, "repair_model", "") or "gemini-3.8-flash"
        body = []
        for start, length, text in parts:
            body.append(f"[{int(start)}s] {text.strip()[:280]}")
        payload = "\n".join(body)[:24000]
        response = client.models.generate_content(
            model=model,
            contents=f"{_HEADING_PROMPT}\n\nLecture length: {int(duration)}s.\n\n{payload}",
        )
        raw = (getattr(response, "text", "") or "").strip()
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        data = json.loads(raw[start:end + 1])
        sections = []
        for item in data.get("sections") or []:
            title = str(item.get("title") or "").strip()
            at = float(item.get("start") or 0)
            if not title:
                continue
            subs = []
            for sub in item.get("subs") or []:
                sub_title = str(sub.get("title") or "").strip()
                if sub_title:
                    subs.append((float(sub.get("start") or at), sub_title))
            sections.append((max(0.0, min(at, duration)), title, sorted(subs)))
        return sections or None
    except Exception:                    # noqa: BLE001 - the rules path must still work
        log.warning("outline: the model call failed, using the rules", exc_info=True)
        return None


def _rules_outline(parts: list[tuple[float, float, str]], duration: float,
                   vocab_hits: list[tuple[float, str]]) -> list[tuple[float, str, list]]:
    """Cut at the longest gaps, name each cut after the term that dominates it."""
    if not parts:
        return [(0.0, "المحاضرة", [])]
    gaps = []
    for (start, length, _text), nxt in zip(parts, parts[1:]):
        gaps.append((nxt[0] - (start + length), nxt[0]))
    gaps.sort(reverse=True)
    cuts: list[float] = []
    target = max(1, int(round(duration / 600)))          # about one section per ten minutes
    for _gap, at in gaps:
        if len(cuts) >= target - 1:
            break
        if at < SECTION_MIN_S:
            continue
        if cuts and at - cuts[-1] < SECTION_MIN_S:
            continue
        if duration - at < SECTION_MIN_S:
            continue
        cuts.append(at)
    if len(cuts) < target - 1 and duration > SECTION_MAX_S:
        # contiguous chunks leave no gap to cut at: spread the cuts evenly
        step = duration / max(target, 1)
        cuts = [step * k for k in range(1, max(target, 1))]
    cuts = [c for c in sorted(set(cuts)) if 0 < c < duration]
    bounds = [0.0] + cuts + [duration]
    out = []
    for index in range(len(bounds) - 1):
        start, end = bounds[index], bounds[index + 1]
        inside = [term for at, term in vocab_hits if start <= at < end]
        # A section is named after its topic when the dictionary hears one, and
        # otherwise simply by its number: never a guessed phrase.
        top = max(set(inside), key=inside.count) if inside else ""
        title = f"الجزء {ar_num(index + 1)}" + (f" — {top}" if top else "")
        out.append((start, title, []))
    return out


# ---------------------------------------------------------------------- render

def build_pdf(path: Path, meta, parts: list[tuple[float, float, str]], cfg=None,
              vocab=None) -> Path:
    """Render the lecture as a designed document."""
    from weasyprint import HTML

    duration = max((start + length for start, length, _ in parts), default=meta.duration_s or 0)
    terms = list(dict.fromkeys(meta.terms or []))
    glosses = getattr(vocab, "glosses", {}) if vocab is not None else {}

    # term hits per piece, so the rules outline can name a section after its topic
    hits: list[tuple[float, str]] = []
    if vocab is not None:
        for start, _length, text in parts:
            low = text.lower()
            for term in terms:
                if term.lower() in low:
                    hits.append((start, term))

    outline = _gemini_outline(cfg, parts, duration) if cfg is not None else None
    source = "gemini" if outline else "rules"
    if not outline:
        outline = _rules_outline(parts, duration, hits)
    log.info("outline from %s: %s", source, [t for _s, t, _sub in outline])

    sections: list[Section] = []
    for index, (start, title, subs) in enumerate(outline):
        end = outline[index + 1][0] if index + 1 < len(outline) else duration
        text = "\n".join(t for s, _l, t in parts if start <= s < end).strip()
        if not text:
            continue
        low = text.lower()
        sec_terms = [t for t in terms if t.lower() in low]
        section = Section(start=start, end=end, title=title, text=text, terms=sec_terms)
        for sub_start, sub_title in subs:
            if start <= sub_start < end:
                section.children.append(Section(start=sub_start, end=end, title=sub_title, text=""))
        sections.append(section)

    font_file = Path(__file__).resolve().parent.parent / "data" / "fonts" / "Cairo-Regular.ttf"
    font_rule = ""
    body_font, head_font = FONT_BODY, FONT_HEAD
    if font_file.exists():
        font_rule = ("@font-face { font-family: 'CairoLocal'; "
                     f"src: url('file://{font_file}'); }}\n")
        body_font = "'CairoLocal'," + FONT_BODY
        head_font = "'CairoLocal'," + FONT_HEAD

    # ---- cover
    chips = "".join(
        f'<span class="chip">{_escape(label)}</span>'
        for label in (clock(duration), f"{meta.words} كلمة" if meta.words else "",
                      meta.date, f"{len(sections)} قسم")
        if label
    )
    cover = f"""
<section class="cover">
  <div class="cover-top"><span class="brand">{_escape(meta.bot_name or 'صاروخ')}</span>
    <span class="brand-sub">تفريغ محاضرة</span></div>
  <h1>{_escape(meta.title)}</h1>
  <div class="chips">{chips}</div>
  <div class="cover-foot"><span>النص الكامل، مقسّم أقسامًا، والمصطلحات الإنجليزية في مواضعها</span></div>
</section>"""

    # ---- table of contents
    def toc_html(pages: dict[str, int] | None = None) -> str:
        if not sections:
            return ""
        rows = []
        for index, s in enumerate(sections, start=1):
            page = (pages or {}).get(f"s{index}")
            number = (f'<span class="toc-page">ص {ar_num(page)}</span>' if page
                      else '<span class="toc-page"></span>')
            rows.append(
                f'<li><a href="#s{index}">{number}<span class="toc-title">{_escape(s.title)}</span>'
                f'<span class="toc-time">{clock(s.start)}</span></a></li>'
            )
        return f'<section class="toc"><h2>المحتوى</h2><ol>{"".join(rows)}</ol></section>'

    toc = toc_html()

    # ---- body
    seen_terms: set[str] = set()
    blocks: list[str] = []
    for index, section in enumerate(sections, start=1):
        color = PALETTE[(index - 1) % len(PALETTE)]
        paras = _paragraphs(section.text)
        rows: list[str] = []
        step = max(15.0, (section.end - section.start) / max(len(paras), 1))
        for n, para in enumerate(paras):
            gutter = f'<span class="tc">{clock(section.start + n * step)}</span>'
            rows.append(f'<div class="line">{gutter}<span class="cell">{_inline(para, section.terms, glosses, seen_terms)}</span></div>')
        panel_terms = "".join(f'<span class="tchip">{_escape(t)}</span>' for t in section.terms[:10])
        panel = (f'<aside class="side"><div class="side-head">مصطلحات القسم</div>'
                 f'<div class="side-body">{panel_terms}</div></aside>') if panel_terms else ""
        subs = "".join(f'<div class="sub"><span class="sub-tc">{clock(c.start)}</span>'
                       f'<span>{_escape(c.title)}</span></div>' for c in section.children)
        blocks.append(f"""
<section class="sec" id="s{index}">
  <div class="bar" style="background:{color}">
    <span class="num">{ar_num(index)}</span>
    <span class="bar-title">{_escape(section.title)}</span>
    <span class="bar-time">{clock(section.start)} – {clock(section.end)}</span>
  </div>
  {subs}
  <div class="body-wrap">{panel}<div class="lines">{''.join(rows)}</div></div>
</section>""")

    document = f"""<!DOCTYPE html>
<html dir="rtl" lang="ar"><head><meta charset="utf-8"><title>{_escape(meta.title)}</title>
<style>
{font_rule}
@page {{
  size: A4; margin: 24mm 16mm 20mm 16mm;
  @top-right {{ content: "{_escape(meta.title)[:55]}"; font-family: {head_font}; font-size: 7.5pt; color: #9aa3ad; }}
  @bottom-center {{ content: counter(page) " / " counter(pages); direction: ltr;
    font-family: {head_font}; font-size: 8pt; color: #9aa3ad; }}
  @bottom-right {{ content: "{_escape(meta.bot_name or 'صاروخ')}"; font-family: {head_font}; font-size: 8pt; color: #a3542a; }}
}}
* {{ box-sizing: border-box; }}
body {{ font-family: {body_font}; font-size: 11pt; line-height: 1.95; color: #1c2530; margin: 0; }}
.cover {{ page-break-after: always; padding-top: 55mm; }}
.cover-top {{ display: flex; justify-content: space-between; align-items: baseline;
  border-bottom: 2px solid #7a3c12; padding-bottom: 6mm; margin-bottom: 14mm; }}
.brand {{ font-family: {head_font}; font-size: 15pt; color: #7a3c12; font-weight: 700; }}
.brand-sub {{ font-family: {head_font}; font-size: 9pt; color: #6b7480; letter-spacing: 2px; }}
h1 {{ font-family: {head_font}; font-size: 26pt; line-height: 1.3; margin: 0 0 10mm 0; color: #16202b; }}
.chips {{ margin-bottom: 12mm; }}
.chip {{ display: inline-block; border: 1px solid #cfd6dd; border-radius: 4px; padding: 2mm 4mm;
  margin: 0 0 3mm 3mm; font-family: {head_font}; font-size: 9pt; color: #4a5560; }}
.cover-foot {{ border-top: 1px solid #e2e7ec; padding-top: 5mm; color: #6b7480; font-size: 9.5pt; }}
.toc {{ page-break-after: always; }}
.toc h2 {{ font-family: {head_font}; font-size: 14pt; color: #7a3c12; margin: 0 0 8mm 0; }}
.toc ol {{ list-style: none; padding: 0; margin: 0; }}
.toc li {{ margin-bottom: 3.5mm; font-size: 10.5pt; }}
.toc a {{ text-decoration: none; color: #1c2530; display: block; }}
.toc-title {{ font-family: {head_font}; }}
.toc-time {{ color: #6b7480; font-size: 9pt; margin-right: 4mm; direction: ltr; unicode-bidi: isolate; }}
.toc-page {{ color: #7a3c12; font-family: {head_font}; font-size: 9.5pt; margin-left: 3mm; }}
.sec {{ margin-bottom: 9mm; break-inside: auto; }}
.bar {{ color: #fff; border-radius: 3px 12px 3px 3px; padding: 2.5mm 4mm; margin: 0 0 3mm 0;
  break-after: avoid-page; break-inside: avoid; }}
.num {{ display: inline-block; background: rgba(255,255,255,.22); border-radius: 6px; padding: 0 2.5mm;
  font-family: {head_font}; font-weight: 700; margin-left: 3mm; }}
.bar-title {{ font-family: {head_font}; font-size: 12pt; }}
.bar-time {{ float: left; font-family: {head_font}; font-size: 8.5pt; color: rgba(255,255,255,.9);
  direction: ltr; unicode-bidi: isolate; }}
.sub {{ font-family: {head_font}; font-size: 10pt; color: #7a3c12; margin: 0 0 2mm 0; }}
.sub-tc {{ color: #9aa3ad; font-size: 8.5pt; margin-left: 3mm; direction: ltr; unicode-bidi: isolate; }}
.body-wrap {{ display: block; }}
.side {{ float: left; width: 30mm; border: 1px solid #e2e7ec; border-radius: 8px;
  padding: 2mm 2.5mm; margin: 0 4mm 3mm 0; font-size: 8pt; }}
.side-head {{ font-family: {head_font}; color: #6b7480; font-size: 7.5pt; margin-bottom: 1.5mm; }}
.tchip {{ display: inline-block; background: #f4f6f8; border: 1px solid #e2e7ec; border-radius: 3px;
  padding: 0 1.5mm; margin: 0 0 1.5mm 0; font-size: 7.5pt; direction: ltr; unicode-bidi: isolate; }}
.lines {{ width: 100%; }}
.line {{ display: block; margin-bottom: 2.2mm; }}
.tc {{ float: left; width: 12mm; color: #9aa3ad; font-size: 7.5pt; font-family: {FONT_MONO};
  direction: ltr; text-align: left; }}
.cell {{ display: block; margin: 0 34mm 0 14mm; text-align: right; }}
.term {{ color: #a3542a; background: rgba(163,84,42,.09); border-radius: 3px; padding: 0 1mm;
  unicode-bidi: isolate; }}
.gloss {{ color: #6b7480; font-size: 8.5pt; }}
</style></head><body>
{cover}
{toc}
{''.join(blocks)}
</body></html>"""
    html_doc = HTML(string=document)
    rendered = html_doc.render()
    pages: dict[str, int] = {}
    for number, page in enumerate(rendered.pages, start=1):
        for anchor in (page.anchors or {}):
            pages.setdefault(anchor, number)
    if pages and toc:
        new_toc = toc_html(pages)
        document = document.replace(toc, new_toc)
        rendered = HTML(string=document).render()
    rendered.write_pdf(str(path))
    return path
