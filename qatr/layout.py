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

# Six muted, print-safe colours. A section takes the next one in order, so a
# long lecture is not one flat colour and never turns into a rainbow: the hues
# sit at the same weight, and the ink on top stays white.
PALETTE = ("#6E3B1F", "#A3542A", "#A9803F", "#5C6E5A", "#45607A", "#6B4A63")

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
    blocks: list[tuple[float, str]] = field(default_factory=list)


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


_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9\-\./'\u2019]*")


def _latin(html_text: str) -> str:
    """An English word inside an Arabic line stays one word: isolated and unbroken."""
    return _LATIN_WORD.sub(lambda m: f'<bdi class="lat">{m.group(0)}</bdi>', html_text)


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
        out.append(_latin(_escape(text[pos:start])))
        shown = text[start:end]
        gloss = ""
        if term not in seen and glosses.get(term):
            seen.add(term)
            gloss = f'<span class="gloss">{_escape(glosses[term])}</span>'
        out.append(f'<bdi class="term">{_escape(shown)}</bdi>{gloss}')
        pos = end
    out.append(_latin(_escape(text[pos:])))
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


def _meta_outline(meta, duration: float):
    """(title, sections) from the model answer, on the times it reported.

    The model sees the transcript with a [mm:ss] on every paragraph and returns
    the time each heading starts at. When any section comes back without a
    usable time, the whole outline falls back to equal shares of the lecture:
    a heading in the wrong place is worse than an even cut.
    """
    outline = getattr(meta, "outline", None) or {}
    items = [item for item in (outline.get("sections") or []) if item.get("title")]
    if not items:
        return None
    starts = [item.get("start") for item in items]
    timed = all(isinstance(value, (int, float)) and value >= 0 for value in starts)
    if timed:
        starts = sorted(max(0.0, min(float(value), duration)) for value in starts)
    step = duration / max(len(items), 1)
    sections = []
    for index, item in enumerate(items):
        start = starts[index] if timed else index * step
        end = (starts[index + 1] if index + 1 < len(starts) else duration) if timed \
            else start + step
        span = max(end - start, 1.0)
        children = [child for child in (item.get("children") or []) if child.get("title")]
        subs = []
        if children:
            child_step = span / max(len(children), 1)
            for position, child in enumerate(children):
                child_start = child.get("start")
                if not isinstance(child_start, (int, float)) or not start <= child_start < end:
                    child_start = start + position * child_step
                subs.append((float(child_start), str(child["title"]).strip()))
            subs.sort(key=lambda pair: pair[0])
        sections.append((start, str(item["title"]).strip(), subs))
    return (outline.get("title") or None), sections


def _sections_from_blocks(blocks: list[dict], duration: float) -> list[Section]:
    """The model's blocks as sections: h1 opens one, h2 nests, p carries the text."""
    sections: list[Section] = []
    for block in blocks:
        kind = str(block.get("type") or "p").lower()
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        start = block.get("start")
        start = float(start) if isinstance(start, (int, float)) else 0.0
        if kind == "h1" or not sections:
            sections.append(Section(start=start, end=duration,
                                    title=text if kind == "h1" else "المحاضرة", text=""))
        elif kind == "h2":
            sections[-1].children.append(Section(start=start, end=duration, title=text, text=""))
        else:
            sections[-1].blocks.append((start, text))
    for index, section in enumerate(sections):
        section.end = sections[index + 1].start if index + 1 < len(sections) else duration
        section.text = "\n".join(piece for _at, piece in section.blocks)
    return sections


def _by_sub(section: Section) -> list[tuple[str, float, list[tuple[float, str]]]]:
    """The section's text under its subtitles: (title, start, [(time, text)]).

    Text goes to the last subtitle that starts before it, so a subtitle always
    has the words that follow it and the lecture reads in order.
    """
    subs = sorted(section.children, key=lambda child: child.start)
    if not subs:
        return [("", section.start, list(section.blocks))]
    groups: list[tuple[str, float, list[tuple[float, str]]]] = []
    for position, sub in enumerate(subs):
        end = subs[position + 1].start if position + 1 < len(subs) else section.end
        paragraphs = [(at, text) for at, text in section.blocks if sub.start <= at < end]
        groups.append((sub.title, sub.start, paragraphs))
    head = [(at, text) for at, text in section.blocks if at < subs[0].start]
    if head:
        groups.insert(0, ("", section.start, head))
    return [group for group in groups if group[2]]


# ------------------------------------------------------------- section planning

_HEADING_PROMPT = """You are given the transcript of an Egyptian medical lecture, split into
timed pieces. Return the lecture's outline as JSON only, no prose:

{"title": "<a 3-7 word title for the whole lecture, Egyptian Arabic>",
 "sections": [{"title": "<2-6 words, Egyptian Arabic>", "start": <seconds from the start>,
               "subs": [{"title": "<2-6 words>", "start": <seconds>}]}]}

Rules: 4 to 12 top-level sections covering the whole lecture; every title names a topic the lecturer
actually talks about, never a summary sentence and never something invented; subtitles only where the
lecturer clearly moves to a new point inside a section; start values must be inside the lecture and
increasing. Arabic only - keep English medical terms in Latin letters when the lecturer says them."""


def _model_outline(cfg, parts: list[tuple[float, float, str]], duration: float):
    """(lecture title, sections) from GitHub Models, or None when it fails."""
    try:
        from . import models

        if not models.available():
            log.info("outline: no model token, using the rules")
            return None
        body = []
        for start, _length, text in parts:
            body.append(f"[{int(start)}s] {text.strip()[:280]}")
        payload = "\n".join(body)[:26000]
        raw = models.chat(f"{_HEADING_PROMPT}\n\nLecture length: {int(duration)}s.\n\n{payload}",
                          max_tokens=3000, temperature=0.2)
        start_at, end_at = raw.find("{"), raw.rfind("}")
        if start_at < 0 or end_at <= start_at:
            return None
        data = json.loads(raw[start_at:end_at + 1])
        title = str(data.get("title") or "").strip()
        sections = []
        for item in data.get("sections") or []:
            name = str(item.get("title") or "").strip()
            at = float(item.get("start") or 0)
            if not name:
                continue
            subs = []
            for sub in item.get("subs") or []:
                sub_title = str(sub.get("title") or "").strip()
                if sub_title:
                    subs.append((float(sub.get("start") or at), sub_title))
            sections.append((max(0.0, min(at, duration)), name, sorted(subs)))
        sections.sort(key=lambda item: item[0])
        if not sections:
            return None
        return title, sections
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

    main_title = meta.title
    model_blocks = (getattr(meta, "outline", None) or {}).get("blocks") or []
    sections: list[Section] = []
    if model_blocks:
        # the formatter returned the finished document: headings and the text
        # it wrote itself, in the order the lecture has them
        sections = _sections_from_blocks(model_blocks, duration)
        title = (meta.outline or {}).get("title")
        if isinstance(title, str) and title.strip():
            meta.title = title.strip()
        log.info("layout: %d sections from %d model blocks", len(sections), len(model_blocks))
        outline = []
    else:
        found = _meta_outline(meta, duration)
        if found is None and cfg is not None:
            found = _model_outline(cfg, parts, duration)
        source = "model" if found else "rules"
        if found:
            main_title, outline = found
        else:
            outline = _rules_outline(parts, duration, hits)
        log.info("outline from %s: %s", source, [t for _s, t, _sub in outline])
        if main_title and main_title.strip() and main_title != meta.title:
            meta.title = main_title.strip()      # cover and running header both read it

    for index, (start, title, subs) in enumerate([] if model_blocks else outline):
        end = outline[index + 1][0] if index + 1 < len(outline) else duration
        blocks_in = [(at, text.strip()) for at, _length, text in parts
                     if start <= at < end and text.strip()]
        if not blocks_in:
            continue
        text = "\n".join(t for _at, t in blocks_in)
        low = text.lower()
        sec_terms = [t for t in terms if t.lower() in low]
        section = Section(start=start, end=end, title=title, text=text, terms=sec_terms,
                          blocks=blocks_in)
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
        inner: list[str] = []
        for sub_title, sub_start, paragraphs in _by_sub(section):
            if sub_title:
                inner.append(f'<h3 class="sub" style="color:{color};border-right-color:{color}">'
                             f'<span class="sub-title">{_escape(sub_title)}</span>'
                             f'<span class="sub-tc">{clock(sub_start)}</span></h3>')
            rows = []
            for at, para in paragraphs:
                gutter = f'<span class="tc">{clock(at)}</span>'
                rows.append(f'<div class="line">{gutter}<span class="cell">'
                            f'{_inline(para, section.terms, glosses, seen_terms)}</span></div>')
            inner.append(f'<div class="lines">{"".join(rows)}</div>')
        blocks.append(f"""
<section class="sec" id="s{index}">
  <div class="bar" style="background:{color}">
    <span class="num">{ar_num(index)}</span>
    <span class="bar-title">{_escape(section.title)}</span>
    <span class="bar-time">{clock(section.start)} – {clock(section.end)}</span>
  </div>
  {''.join(inner)}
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
  @bottom-right {{ content: "{_escape(meta.bot_name or 'صاروخ')}"; font-family: {head_font}; font-size: 8pt; color: {PALETTE[1]}; }}
}}
* {{ box-sizing: border-box; }}
body {{ font-family: {body_font}; font-size: 11pt; line-height: 1.95; color: #1c2530; margin: 0; }}
.cover {{ page-break-after: always; padding-top: 55mm; }}
.cover-top {{ display: flex; justify-content: space-between; align-items: baseline;
  border-bottom: 2px solid {PALETTE[0]}; padding-bottom: 6mm; margin-bottom: 14mm; }}
.brand {{ font-family: {head_font}; font-size: 15pt; color: {PALETTE[0]}; font-weight: 700; }}
.brand-sub {{ font-family: {head_font}; font-size: 9pt; color: #6b7480; letter-spacing: 2px; }}
h1 {{ font-family: {head_font}; font-size: 26pt; line-height: 1.3; margin: 0 0 10mm 0; color: #16202b; }}
.chips {{ margin-bottom: 12mm; }}
.chip {{ display: inline-block; border: 1px solid #cfd6dd; border-radius: 4px; padding: 2mm 4mm;
  margin: 0 0 3mm 3mm; font-family: {head_font}; font-size: 9pt; color: #4a5560; }}
.cover-foot {{ border-top: 1px solid #e2e7ec; padding-top: 5mm; color: #6b7480; font-size: 9.5pt; }}
.toc {{ page-break-after: always; }}
.toc h2 {{ font-family: {head_font}; font-size: 14pt; color: {PALETTE[0]}; margin: 0 0 8mm 0; }}
.toc ol {{ list-style: none; padding: 0; margin: 0; }}
.toc li {{ margin-bottom: 3.5mm; font-size: 10.5pt; }}
.toc a {{ text-decoration: none; color: #1c2530; display: block; }}
.toc-title {{ font-family: {head_font}; }}
.toc-time {{ color: #6b7480; font-size: 9pt; margin-right: 4mm; direction: ltr; unicode-bidi: isolate; }}
.toc-page {{ color: {PALETTE[0]}; font-family: {head_font}; font-size: 9.5pt; margin-left: 3mm; }}
.sec {{ margin-bottom: 9mm; break-inside: auto; }}
.bar {{ color: #fff; border-radius: 3px 12px 3px 3px; padding: 2.5mm 4mm; margin: 0 0 3mm 0;
  break-after: avoid-page; break-inside: avoid; }}
.num {{ display: inline-block; background: rgba(255,255,255,.22); border-radius: 6px; padding: 0 2.5mm;
  font-family: {head_font}; font-weight: 700; margin-left: 3mm; }}
.bar-title {{ font-family: {head_font}; font-size: 12pt; }}
.bar-time {{ float: left; font-family: {head_font}; font-size: 8.5pt; color: rgba(255,255,255,.9);
  direction: ltr; unicode-bidi: isolate; }}
.sub {{ font-family: {head_font}; font-size: 12pt; font-weight: 700; margin: 6mm 0 2.5mm 0;
  padding: 0 3mm 0 0; border-right: 3px solid #A3542A; break-after: avoid; break-inside: avoid; }}
.sub-title {{ display: inline; }}
.sub-tc {{ color: #9aa3ad; font-size: 8pt; margin-right: 3mm; direction: ltr;
  unicode-bidi: isolate; font-weight: 400; }}
.lines {{ width: 100%; }}
.line {{ display: block; margin-bottom: 2.2mm; }}
.tc {{ float: left; width: 12mm; color: #9aa3ad; font-size: 7.5pt; font-family: {FONT_MONO};
  direction: ltr; text-align: left; }}
.cell {{ display: block; margin: 0 20mm 0 14mm; text-align: right; }}
.lat {{ direction: ltr; unicode-bidi: isolate; white-space: nowrap; }}
.term {{ color: {PALETTE[1]}; background: rgba(163,84,42,.09); border-radius: 3px; padding: 0 1mm;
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
