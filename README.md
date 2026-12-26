# قَطْر | Train — Arabic lecture transcription bot

Send it a lecture recording, get back TXT, SRT, DOCX and a styled Arabic PDF,
with English medical terms kept in English.

## Shape (and why it is not a VM)

He has no payment card, so Oracle Cloud and Google Cloud are out (both require
one at signup), and every no-card "free VM" in 2026 either sleeps, has no disk,
or needs a paid plan for compute. What is live now is free, card-free, and uses
only accounts he already has: GitHub, and a free Cloudflare Worker.

```
Telegram ──▶ Cloudflare Worker  https://qatr.mostavanady.workers.dev/tg
              │  answers /start /help /status /cancel in ~0.1 s
              │  writes the recording to Cloudflare KV (job:<status>:…)
              └─ repository_dispatch ──▶ GitHub Actions starts within seconds
                                            │ download (≤20 MB) or direct link
                                            │ ffmpeg: silence-aware chunking
                                            │ Gemini Transcribe 1 (free)
                                            │ stitch → medical-term rewriting
                                            ▼
                                         TXT + SRT + DOCX + PDF ──▶ Telegram
```

The webhook is the front door, so nothing waits for a timer: the reply is
immediate and the transcription starts within a minute. A 10-minute schedule
still runs `qatr/cli.py drain` as a safety net for a dispatch that never landed.
The old polling shape (`qatr/poll.py`, `state/queue.json`) is kept as a
fallback for the case where no Worker is deployed.

A self-hosted Bot API server (built once into the Actions cache, started by the
workflow when `API_ID`/`API_HASH` are set) lifts Telegram's 20 MB bot download
cap to 2 GB. If that server does not come up, the run falls back to the cloud
API on its own.

Limits, plainly: without the local server a bot can only fetch files up to
20 MB, so a long lecture arrives as a Voice Note, a share link, or a file up to
2 GB with the server running;
the free Gemini allowance is about 300 requests a day, roughly 100 two-hour
lectures.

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
| `qatr/poll.py` | Fallback polling run (only when no webhook is deployed) |
| `qatr/jsonstore.py` | Queue state in `state/queue.json` (committed by the workflow) |
| `qatr/kvstore.py` | Job queue in Cloudflare KV (status lives in the key name) |
| `worker/worker.js` | The webhook: instant replies, KV queue, dispatch to Actions |
| `.github/workflows/poll.yml` | Runs one dispatched recording, plus a 10-minute drain |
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
