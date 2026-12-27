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


def write_pdf(path: Path, meta: DocMeta, sections: list[tuple[float | None, str]]) -> Path:
    from weasyprint import HTML

    blocks: list[str] = []
    for marker, text in sections:
        piece = ["<section>"]
        if marker is not None:
            piece.append(f'<div class="mark"><span class="dot"></span>{_clock(marker)}</div>')
        for para in paragraphs(text):
            piece.append(f"<p>{html.escape(para)}</p>")
        piece.append("</section>")
        blocks.append("".join(piece))

    chips = "".join(
        f'<span class="chip">{html.escape(str(value))}</span>'
        for value in (meta.duration_text, meta.date, meta.mode)
        if value
    )
    document = f"""<!DOCTYPE html>
<html dir="rtl" lang="ar"><head><meta charset="utf-8"><title>{html.escape(meta.title)}</title>
<style>
@page {{ size: A4; margin: 18mm 16mm 20mm 16mm;
  @bottom-center {{ content: counter(page); font-family: {FONT_HEAD}; font-size: 8.5pt; color: #93a1b1; }} }}
* {{ box-sizing: border-box; }}
body {{ font-family: {FONT_BODY}; font-size: 11.5pt; line-height: 1.95; color: #1c2530; margin: 0; }}
.cover {{ background: linear-gradient(135deg, #0d3b4f 0%, #146b6b 100%); color: #fff;
  border-radius: 14px; padding: 20px 22px 18px 22px; margin-bottom: 22px; }}
.kicker {{ font-family: {FONT_HEAD}; font-size: 9pt; letter-spacing: 2px; opacity: .85; margin-bottom: 8px; }}
h1 {{ font-family: {FONT_HEAD}; font-size: 19pt; line-height: 1.4; margin: 0 0 12px 0; font-weight: 700; }}
.chip {{ display: inline-block; background: rgba(255,255,255,.16); border: 1px solid rgba(255,255,255,.25);
  border-radius: 20px; padding: 3px 12px; margin-left: 8px; font-family: {FONT_HEAD}; font-size: 9pt; }}
.ltr {{ unicode-bidi: isolate; white-space: nowrap; }}
section {{ margin-bottom: 6px; }}
p {{ margin: 0 0 10px 0; text-align: right; }}
.mark {{ font-family: {FONT_HEAD}; font-size: 9pt; color: #0f6b62; background: #e7f4f1; border: 1px solid #c6e6df;
  border-radius: 18px; padding: 3px 12px; display: inline-block; margin: 16px 0 10px 0; }}
.dot {{ display: inline-block; width: 6px; height: 6px; border-radius: 3px; background: #0f6b62;
  margin-left: 6px; vertical-align: 1px; }}
</style></head><body>
<div class="cover"><div class="kicker">تفريغ محاضرة</div>
<h1>{_protect_latin(meta.title)}</h1><div>{chips}</div></div>
{''.join(blocks)}
</body></html>"""
    HTML(string=document).write_pdf(str(path))
    return path
