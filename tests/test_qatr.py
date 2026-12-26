"""Offline end-to-end test for قَطْر: no Telegram, no API key, no network.

A fake Telegram and a fake engine stand in for the network; everything else -
chunking, term rewriting, stitching, TXT/SRT/DOCX/PDF - is the real code.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from qatr.audio import detect_silences, plan_chunks, probe_duration  # noqa: E402
from qatr.config import Config  # noqa: E402
from qatr.formats import DocMeta, write_docx, write_pdf, write_srt, write_txt  # noqa: E402
from qatr.store import SQLiteStore  # noqa: E402
from qatr.terms import Vocabulary  # noqa: E402
from qatr.worker import process_job  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS  " if ok else "FAIL  ") + name + (f"   [{detail}]" if detail else ""))
    if not ok:
        FAILS.append(name)


def make_audio(path: Path, duration: int, period: int = 120, gap: int = 2) -> None:
    graph = f"volume=enable='lt(mod(t,{period}),{gap})':volume=0"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", f"sine=frequency=440:sample_rate=16000:duration={duration}",
         "-af", graph, "-c:a", "libmp3lame", "-b:a", "32k", str(path)],
        check=True,
    )


class FakeTelegram:
    def __init__(self, source: Path):
        self.source = source
        self.messages: list[str] = []
        self.documents: list[tuple[str, int]] = []
        self.captions: list[str | None] = []
        self.edits: list[str] = []

    def get_file(self, file_id: str):
        return "fake/path.mp3", self.source.stat().st_size

    def download(self, file_path: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.source, dest)
        return dest

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append(text)
        return {"message_id": len(self.messages)}

    def edit_message(self, chat_id, message_id, text):
        self.edits.append(text)

    def send_document(self, chat_id, path: Path, filename=None, caption=None):
        self.documents.append((Path(path).name, Path(path).stat().st_size))
        self.captions.append(caption)
        return {"ok": True}


class FakeEngine:
    name = "fake"

    def transcribe(self, path: Path, seconds: float, terms: list[str]) -> str:
        return (
            "النهاردة هنتكلم عن الروتي تركف والامبانجمنت سندروم. "
            "الاختبار الأساسي هو الأمتي كانتس، ولو إيجابي بنفكر في التير. "
            "العلاج بيبدأ بالكنسرفتيف ماناجمنت."
        )


def test_pipeline(tmp: Path) -> None:
    audio = tmp / "lecture.mp3"
    make_audio(audio, 420)
    store = SQLiteStore(tmp / "jobs.db")
    store.add_user(42, "mostafa")
    job_id = store.enqueue(42, 42, "mostafa", file_id="f1", file_name="محاضرة الكتف.mp3",
                           file_size=audio.stat().st_size, message_id=1)
    job = store.claim_next()
    check("job claimed", job is not None and job["id"] == job_id)

    cfg = Config(bot_token="x", work_dir=tmp / "work", sqlite_path=tmp / "jobs.db",
                 chunk_seconds=120, output_formats=("txt", "srt", "docx", "pdf"))
    (tmp / "work").mkdir(exist_ok=True)
    tg = FakeTelegram(audio)
    status = process_job(cfg, store, job, tg=tg, engine=FakeEngine())

    check("job finished", status == "done", status)
    check("four documents sent", len(tg.documents) == 4, str(tg.documents))
    names = [n for n, _ in tg.documents]
    for ext in ("txt", "srt", "docx", "pdf"):
        check(f"{ext} delivered", any(n.endswith("." + ext) for n in names), str(names))
    check("progress was reported", len(tg.messages) >= 2, f"{len(tg.messages)} messages")
    check("captions carry the format name only",
          all(c in ("PDF", "Word", "نص", "ترجمة") for c in tg.captions), str(tg.captions))
    check("no completion commentary is sent",
          not any(("خلصت" in m) or ("كلمة" in m) or ("المصطلحات" in m) for m in tg.messages),
          str(tg.messages))

    stored = store.get(job_id)
    check("status in the database", stored["status"] == "done", stored["status"])
    check("duration stored", stored["duration_s"] and stored["duration_s"] > 400, str(stored["duration_s"]))
    check("source file cleaned up", not any((tmp / "work").glob("qatr-*/source*")))


def test_term_rewriting_in_output(tmp: Path) -> None:
    vocab = Vocabulary.load()
    text = "النهاردة هنتكلم عن الروتي تركف والامبانجمنت سندروم"
    out, hits = vocab.rewrite(text)
    check("rotator cuff restored to English", "rotator cuff" in out, out)
    check("impingement syndrome restored", "impingement syndrome" in out, out)
    check("plain Arabic is untouched", "النهاردة" in out)
    untouched = "وردة حمراء في الجنينة"
    check("no false positive on ordinary words", vocab.rewrite(untouched)[0] == untouched)


def test_formats(tmp: Path) -> None:
    vocab = Vocabulary.load()
    text = ("النهاردة هنتكلم عن rotator cuff والـ impingement syndrome. "
            "الاختبار الأساسي هو empty can test.") * 40
    segments = [(0.0, 120.0, text[: len(text) // 2]), (120.0, 240.0, text[len(text) // 2:])]
    meta = DocMeta.now("محاضرة: Shoulder Impingement", 240.0, mode="verbatim", model="fake")
    meta.terms = ("rotator cuff", "impingement syndrome")

    txt = write_txt(tmp / "a.txt", meta, text)
    srt = write_srt(tmp / "a.srt", segments)
    docx = write_docx(tmp / "a.docx", meta, text)
    pdf = write_pdf(tmp / "a.pdf", meta, [(None, segments[0][2]), (120.0, segments[1][2])])

    check("txt has the transcript", "rotator cuff" in txt.read_text(encoding="utf-8"))
    srt_text = srt.read_text(encoding="utf-8")
    check("srt has cue numbers and arrows", srt_text.startswith("1\n00:00:00,000 --> 00:02:00,000"), srt_text[:60])
    check("docx is a real zip", docx.read_bytes()[:2] == b"PK" and docx.stat().st_size > 5000,
          f"{docx.stat().st_size}B")
    check("pdf is a real pdf", pdf.read_bytes()[:4] == b"%PDF" and pdf.stat().st_size > 5000,
          f"{pdf.stat().st_size}B")
    pages = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True).stdout
    check("pdf has pages", "Pages:" in pages, pages.split("Pages:")[1].split("\n")[0].strip() if "Pages:" in pages else "")

    from docx import Document
    document = Document(str(docx))
    joined = "\n".join(p.text for p in document.paragraphs)
    check("docx carries the Arabic text", "النهاردة" in joined)
    check("docx keeps the English term", "rotator cuff" in joined)

    out = ROOT / "out"
    out.mkdir(exist_ok=True)
    shutil.copy(pdf, out / "sample-transcript.pdf")
    shutil.copy(docx, out / "sample-transcript.docx")
    shutil.copy(srt, out / "sample-transcript.srt")
    print(f"      samples: {out}")


def test_too_big(tmp: Path) -> None:
    store = SQLiteStore(tmp / "big.db")
    store.add_user(7, "x")
    job_id = store.enqueue(7, 7, "x", file_id="f2", file_name="big.m4a",
                           file_size=30 * 1024 * 1024, message_id=1)
    job = store.claim_next()
    cfg = Config(bot_token="x", work_dir=tmp / "work2", sqlite_path=tmp / "big.db")
    (tmp / "work2").mkdir(exist_ok=True)
    tg = FakeTelegram(tmp / "lecture.mp3")
    status = process_job(cfg, store, job, tg=tg, engine=FakeEngine())
    check("oversized file refused", status == "failed", status)
    check("user told how to fix it", any("Voice Note" in m or "لينك" in m for m in tg.messages),
          str(tg.messages[-1:]))
    check("nothing was sent as a document", not tg.documents)


def test_store(tmp: Path) -> None:
    store = SQLiteStore(tmp / "queue.db")
    store.add_user(1, "a")
    first = store.enqueue(1, 1, "a", file_id="x", file_name="1.mp3", file_size=1)
    second = store.enqueue(1, 1, "a", file_id="y", file_name="2.mp3", file_size=1)
    check("queue is FIFO", store.claim_next()["id"] == first)
    check("position counts what is ahead", store.pending_position(second) == 1,
          str(store.pending_position(second)))
    store.set_status(first, "done")
    check("counts follow the status", store.counts().get("done") == 1, str(store.counts()))
    check("user stats count the jobs", store.stats(1)["total"] == 2, str(store.stats(1)))


def test_formats_for() -> None:
    from qatr.cli import formats_for

    check("a picked format wins", formats_for({"fmt": "pdf"}) == ("pdf",), str(formats_for({"fmt": "pdf"})))
    check("word is a valid pick", formats_for({"fmt": "docx"}) == ("docx",))
    check("junk falls back to the default", formats_for({"fmt": "exe"}) is None)
    check("no pick falls back to the default", formats_for({}) is None)


def test_chosen_format_only(tmp: Path) -> None:
    """When he picks one format, only that one is delivered."""
    audio = tmp / "one.mp3"
    make_audio(audio, 60)
    store = SQLiteStore(tmp / "one.db")
    store.add_user(7, "mostafa")
    store.enqueue(7, 7, "mostafa", file_id="f7", file_name="lecture.mp3",
                  file_size=audio.stat().st_size, message_id=1)
    job = store.claim_next()
    cfg = Config(bot_token="x", work_dir=tmp / "work2", sqlite_path=tmp / "one.db",
                 chunk_seconds=120, output_formats=("pdf",))
    (tmp / "work2").mkdir(exist_ok=True)
    tg = FakeTelegram(audio)
    process_job(cfg, store, job, tg=tg, engine=FakeEngine())
    names = [n for n, _ in tg.documents]
    check("exactly one file delivered", len(names) == 1, str(names))
    check("the chosen format was delivered", bool(names) and names[0].endswith(".pdf"), str(names))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="qatr-test-"))
    try:
        test_formats_for()
        test_chosen_format_only(tmp)
        print("— terms —")
        test_term_rewriting_in_output(tmp)
        print("— formats —")
        test_formats(tmp)
        print("— store —")
        test_store(tmp)
        print("— end to end with a fake Telegram and a fake engine —")
        test_pipeline(tmp)
        print("— oversized file —")
        test_too_big(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print()
    if FAILS:
        print(f"{len(FAILS)} check(s) failed: {FAILS}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
