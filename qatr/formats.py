"""Output files: TXT, SRT, DOCX and the styled Arabic PDF."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .stitch import paragraphs

FONT_BODY = '"Cairo","Noto Naskh Arabic","Noto Sans Arabic","Amiri",serif'
FONT_HEAD = '"Cairo","Noto Kufi Arabic","Noto Sans Arabic",sans-serif'
LATIN_RUN = re.compile(r"([A-Za-z][A-Za-z0-9'\-.,&/ ]*[A-Za-z0-9]|[A-Za-z])")


@dataclass
class DocMeta:
    title: str
    date: str
    duration_s: float
    mode: str = "verbatim"
    model: str = ""
    terms: tuple[str, ...] = ()

    @property
    def duration_text(self) -> str:
        return _clock(self.duration_s)

    @classmethod
    def now(cls, title: str, duration_s: float, **kwargs) -> "DocMeta":
        return cls(title=title, date=datetime.now().strftime("%Y-%m-%d"),
                   duration_s=duration_s, **kwargs)


def _clock(seconds: float, comma: bool = False) -> str:
    seconds = max(0.0, float(seconds))
    ms = int(round((seconds - int(seconds)) * 1000))
    total = int(seconds)
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    sep = "," if comma else ":"
    if comma:
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _protect_latin(text: str) -> str:
    escaped = html.escape(text)
    return LATIN_RUN.sub(lambda m: f'<span class="ltr" dir="ltr">{m.group(1)}</span>', escaped)


def write_txt(path: Path, meta: DocMeta, text: str) -> Path:
    header = [
        meta.title,
        f"المدة: {meta.duration_text}   |   النمط: {meta.mode}   |   الموديل: {meta.model}",
        f"تاريخ التفريغ: {meta.date}",
        f"مصطلحات إنجليزي اتحفظت: {', '.join(meta.terms) if meta.terms else 'لا شيء'}",
        "=" * 60,
        "",
    ]
    path.write_text("\n".join(header) + text.strip() + "\n", encoding="utf-8")
    return path


def write_srt(path: Path, segments: list[tuple[float, float, str]]) -> Path:
    blocks: list[str] = []
    for index, (start, end, text) in enumerate(segments, start=1):
        blocks.append(f"{index}\n{_clock(start, True)} --> {_clock(end, True)}\n{text.strip()}\n")
    path.write_text("\n".join(blocks), encoding="utf-8")
    return path


def write_docx(path: Path, meta: DocMeta, text: str) -> Path:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Arial"
    style.font.size = Pt(12)
    style.element.rPr.rFonts.set(qn("w:cs"), "Arial")

    heading = doc.add_paragraph()
    heading.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    run = heading.add_run(meta.title)
    run.bold = True
    run.font.size = Pt(16)
    run.font.color.rgb = RGBColor(0x0D, 0x3B, 0x4F)

    info = doc.add_paragraph()
    info.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    info_run = info.add_run(f"{meta.duration_text} • {meta.date} • {meta.mode}")
    info_run.font.size = Pt(9)
    info_run.font.color.rgb = RGBColor(0x66, 0x70, 0x7A)

    for block in text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        if block.startswith("## "):
            paragraph = doc.add_paragraph()
            paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            head = paragraph.add_run(block[3:])
            head.bold = True
            head.font.size = Pt(13)
            head.font.color.rgb = RGBColor(0x0F, 0x6B, 0x62)
        else:
            paragraph = doc.add_paragraph(block)
            paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            paragraph.paragraph_format.space_after = Pt(8)
            paragraph.paragraph_format.line_spacing = 1.5

    doc.save(str(path))
    return path


def _rgb(hex_color: str) -> tuple[int, int, int]:
    value = hex_color.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _rgba(hex_color: str, alpha: float) -> str:
    r, g, b = _rgb(hex_color)
    return f"rgba({r},{g},{b},{alpha})"


def _shade(hex_color: str, factor: float = 0.62) -> str:
    r, g, b = _rgb(hex_color)
    return "#%02x%02x%02x" % (int(r * factor), int(g * factor), int(b * factor))


def _highlight(text: str, color: str = "#c9752a", seen: set[str] | None = None) -> str:
    """Escape, then isolate every Latin run so it keeps its own order inside RTL text.

    <bdi> gives each English term its own bidirectional context, which stops
    "impingement syndrome والـ rotator cuff" from coming out reversed.

    Only the first time a term appears in a section is marked strongly; after
    that it is plain text, so the eye lands on the new term instead of on a
    page where every English word is coloured.
    """
    seen = seen if seen is not None else set()
    strong = f' style="background:{_rgba(color, 0.16)};color:{_shade(color)}"'
    pieces: list[str] = []
    pos = 0
    # Escape piece by piece around each Latin run. Escaping the whole string
    # first lets the run regex match inside an entity ("&#x27;" -> "&#<bdi>x27</bdi>;"),
    # which is how a stray "x27&#x27;" once reached a page.
    for match in LATIN_RUN.finditer(text):
        pieces.append(html.escape(text[pos:match.start()]))
        run = match.group(1).rstrip(" ")
        tail = match.group(1)[len(run):]
        key = run.lower()
        # Inside an isolate WeasyPrint will break a Latin run anywhere rather
        # than at its spaces ("insufficienc|cy"), so multi-word runs get a
        # zero-width space after each word: they may break between words only.
        body = html.escape(run).replace(" ", " \u200b") if " " in run else html.escape(run)
        # A whole English phrase is not "the term": let it wrap like normal text.
        if len(run.split()) > 2:
            pieces.append(f'<bdi class="ltr">{body}</bdi>')
        elif key in seen:
            pieces.append(f'<bdi class="ltr">{body}</bdi>')
        else:
            seen.add(key)
            pieces.append(f'<bdi class="term"{strong}>{body}</bdi>')
        pieces.append(html.escape(tail))
        pos = match.end()
    pieces.append(html.escape(text[pos:]))
    return "".join(pieces)


def _ar_num(n: int) -> str:
    return str(n).translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))


def write_pdf(path: Path, meta: DocMeta, sections: list[tuple[float | None, str]]) -> Path:
    from weasyprint import HTML

    font_file = Path(__file__).resolve().parent.parent / "data" / "fonts" / "Cairo-Regular.ttf"
    font_rule = ""
    if font_file.exists():
        font_rule = ("@font-face { font-family: 'CairoLocal'; "
                     f"src: url('file://{font_file}'); }}\n")
    body_font = ("'CairoLocal'," + FONT_BODY) if font_rule else FONT_BODY
    head_font = ("'CairoLocal'," + FONT_HEAD) if font_rule else FONT_HEAD

    palette = ["#c9752a", "#0f766e", "#4f46e5", "#b45309", "#9d174d", "#3f6212"]
    blocks: list[str] = []
    for index, (marker, text) in enumerate(sections, start=1):
        color = palette[(index - 1) % len(palette)]
        clock = (f'<span class="secc"><span class="ltr">{_clock(marker)}</span></span>'
                 if marker is not None else "")
        head = (f'<div class="sechead" style="background:{color}">'
                f'<span class="secnum">{_ar_num(index)}</span>'
                f'<span class="seclabel">المقطع {_ar_num(index)}</span>{clock}</div>')
        seen: set[str] = set()
        body = "".join(f"<p>{_highlight(para, color, seen)}</p>" for para in paragraphs(text))
        panel = (f"background:{_rgba(color, 0.07)};border:1px solid {_rgba(color, 0.22)};"
                 f"border-top:0;border-right:4px solid {color};"
                 "border-radius:0 0 12px 12px;padding:12px 16px 4px 16px;margin-bottom:18px")
        blocks.append(f'<section style="{panel}">{head}{body}</section>')

    chips = "".join(
        f'<span class="chip">{html.escape(str(value))}</span>'
        for value in (meta.duration_text, meta.date) if value
    )
    terms = [t for t in (meta.terms or []) if t][:28]
    term_chips = "".join(f'<span class="tchip ltr">{html.escape(t)}</span>' for t in terms)
    terms_block = (
        '<div class="terms"><div class="terms-head">المصطلحات الإنجليزية في المحاضرة</div>'
        f'<div class="terms-body">{term_chips}</div></div>' if terms else ""
    )

    document = f"""<!DOCTYPE html>
<html dir="rtl" lang="ar"><head><meta charset="utf-8"><title>{html.escape(meta.title)}</title>
<style>
{font_rule}
@page {{ size: A4; margin: 17mm 15mm 18mm 15mm;
  @top-right {{ content: "{html.escape(meta.title)[:60]}"; font-family: {head_font}; font-size: 8pt; color: #c3cad2; }}
  @bottom-center {{ content: counter(page) " / " counter(pages); direction: ltr; font-family: {head_font}; font-size: 8pt; color: #a7b0ba; }}
  @bottom-right {{ content: "قَطْر"; font-family: {head_font}; font-size: 8pt; color: #d9a05b; }} }}
* {{ box-sizing: border-box; }}
body {{ font-family: {body_font}; font-size: 11.5pt; line-height: 2.0; color: #1b2430; margin: 0; }}
.cover {{ background: linear-gradient(135deg, #2b1608 0%, #7a3c12 55%, #c9752a 100%); color: #fff;
  border-radius: 16px; padding: 22px 24px 20px 24px; margin-bottom: 16px; }}
.kicker {{ font-family: {head_font}; font-size: 8.5pt; letter-spacing: 3px; opacity: .8; margin-bottom: 10px; }}
h1 {{ font-family: {head_font}; font-size: 20pt; line-height: 1.35; margin: 0 0 14px 0; font-weight: 700; }}
.chip {{ display: inline-block; background: rgba(255,255,255,.14); border: 1px solid rgba(255,255,255,.3);
  border-radius: 20px; padding: 3px 12px; margin-left: 8px; font-family: {head_font}; font-size: 8.5pt; }}
.terms {{ background: #fff8ef; border: 1px solid #f2dcc0; border-radius: 12px; padding: 12px 16px 14px 16px;
  margin-bottom: 20px; }}
.terms-head {{ font-family: {head_font}; font-size: 9pt; color: #9a5a1a; margin-bottom: 8px; letter-spacing: .5px; }}
.tchip {{ display: inline-block; background: #fff; border: 1px solid #e8cba6; color: #7a3c12;
  border-radius: 14px; padding: 2px 9px; margin: 0 0 5px 5px; font-size: 8.5pt; }}
section {{ margin-bottom: 14px; }}
.sechead {{ display: block; break-after: avoid; margin: 0 -16px 10px -16px; padding: 7px 16px 7px 16px;
  border-radius: 0 12px 0 0; color: #fff; overflow: hidden; }}
.secnum {{ display: inline-block; background: rgba(255,255,255,.22); color: #fff; border-radius: 8px;
  padding: 1px 9px; font-family: {head_font}; font-size: 9pt; margin-left: 7px; font-weight: 700; }}
.seclabel {{ font-family: {head_font}; font-size: 10pt; color: #fff; }}
.secc {{ float: left; font-family: {head_font}; font-size: 8.5pt; color: rgba(255,255,255,.85); }}
p {{ margin: 0 0 9px 0; text-align: right; }}
.term {{ font-weight: 600; padding: 0 2px; border-radius: 4px; unicode-bidi: isolate;
  white-space: nowrap; }}
.ltr {{ unicode-bidi: isolate; }}
</style></head><body>
<div class="cover"><div class="kicker">تفريغ محاضرة · قَطْر</div>
<h1>{_protect_latin(meta.title)}</h1><div>{chips}</div></div>
{terms_block}
{''.join(blocks)}
</body></html>"""
    HTML(string=document).write_pdf(str(path))
    return path
