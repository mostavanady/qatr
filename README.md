# قَطْر | Train — Arabic lecture transcription bot

Send it a lecture recording, get back TXT, SRT, DOCX and a styled Arabic PDF,
with English medical terms kept in English.

## Shape (and why it is not a VM)

He has no payment card, so Oracle Cloud and Google Cloud are out (both require
one at signup), and every no-card "free VM" in 2026 either sleeps, has no disk,
or needs a paid plan for compute. The shape below is free, card-free, and needs
one account he already has to create: GitHub.

```
GitHub Actions (public repo, cron every 5 minutes)
   │  getUpdates  ──▶ answers /start /help /status /cancel, queues recordings
   │  claim one job ──▶ download (≤20 MB) or direct link
   │  ffmpeg: silence-aware chunking
   │  Gemini Transcribe 1 (free) → stitch → medical-term rewriting
   │  TXT + SRT + DOCX + PDF
   ▼
Telegram Bot API  ──▶  the user
   │
state/queue.json  (committed back by the workflow, so the queue survives)
```

Cost of this shape, plainly: a few minutes of latency per job (5-minute
schedule, and GitHub can start late), and the queue lives in git rather than a
database. The repository has to be public: a private repo's 2,000 free Actions
minutes a month cannot carry a 5-minute schedule.

## What is in the box

| Path | What it is |
| --- | --- |
| `qatr/config.py` | Every setting, and the name `Train \| قَطْر` in one place |
| `qatr/worker.py` | The job processor: fetch → chunk → transcribe → stitch → send |
| `qatr/audio.py` | ffprobe, silencedetect, chunk planning, chunk extraction |
| `qatr/engines.py` | Gemini Transcribe 1, Groq, Cloudflare Workers AI, key checks, TPM pacing |
| `qatr/terms.py` | Medical vocabulary: prompt biasing + curated Arabic→English rewrite |
| `qatr/formats.py` | TXT, SRT, DOCX (RTL), styled PDF (WeasyPrint) |
| `qatr/store.py` | SQLite and D1 backends behind one interface |
| `qatr/telegram.py` | Bot API client: getFile, download, sendDocument, webhook |
| `qatr/local_engine.py` | Optional faster-whisper engine for a machine that has RAM |
| `qatr/poll.py` | One polling run: read updates, answer, queue, process one job |
| `qatr/jsonstore.py` | Queue state in `state/queue.json` (committed by the workflow) |
| `.github/workflows/poll.yml` | The cron that runs it every 5 minutes |
| `tests/test_qatr.py` | Offline end-to-end test (no token, no key, no network) |

## Run the tests

```
python3 tests/test_qatr.py     # pipeline, formats, store, worker
python3 tests/test_poll.py     # the polling shape: offsets, queueing, no repeats
```

Last run: all checks passed — four documents produced and delivered through a
fake Telegram, terms restored to English, SRT cues correct, DOCX opens with the
Arabic intact, PDF renders (checked by eye), oversized files refused with the
compression advice, queue FIFO and position correct.

## Run it locally

```
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN=...  GEMINI_API_KEY=...
python -m qatr.cli transcribe lecture.mp3 --formats txt,srt,docx,pdf
```

## Honest limits

* **Gemini free tier is the ceiling.** 300 requests/day; at 40-minute chunks that
  is exactly 200 audio-hours a day with zero retry headroom. 100 users × a
  2-hour lecture = 300 requests = the whole daily quota. Groq free is 2 audio
  hours/day (verified: 7,200 audio-seconds) and Cloudflare Workers AI about
  3.5 hours/day, so the fallbacks add hours, not another 200.
* **20 MB is the Bot API download limit.** Two hours at 16 kbps opus is ~14 MB,
  which is why the bot asks for a voice note, a compressed file, or a direct link.
* **Open-source models need a machine.** faster-whisper is implemented
  (`ENGINE=whisper`) and measured (small: 0.21x realtime on one core, 768 MB
  RAM), but with no server there is nowhere free to run it. In this shape the
  transcription is a free hosted API.
* **Cron latency.** GitHub's scheduler can delay a run by several minutes; the
  user sees "في الطابور" until it starts.
