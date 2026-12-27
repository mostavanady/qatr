#!/usr/bin/env python3
"""Keyless free-LLM formatting for the Rocket bot (tested 2026-12-28).

One call per chunk returns Arabic title + section outline + English-term map.
Endpoint: https://text.pollinations.ai/openai  (OpenAI-compatible, anonymous tier)
Free tier: 1 reply / 45 s / network -> space calls, retry on 402/429.
Everything degrades to {} on failure; the caller must fall back to local heuristics.
"""
import json, logging, os, re, sys, time, urllib.request, urllib.error

log = logging.getLogger("qatr.llm_fmt")

ENDPOINT = "https://text.pollinations.ai/openai"
RATE_WAIT = 48
MAX_TRIES = 4
CHUNK = 6000   # the free tier counts bytes: Arabic doubles, so 6000 characters fits

SYS = "You reply only with JSON."

PROMPT = (
    'The text is an Arabic transcript of a medical lecture. Every paragraph starts with its time '
    'in the recording, written [mm:ss].\n'
    'Return JSON only, exactly: {"title":"...","sections":[{"title":"...","start":"mm:ss",'
    '"children":[{"title":"...","start":"mm:ss"}]}],"terms":[["<arabic as in text>","<english latin>"]]}\n\n'
    'title: short ARABIC title for the lecture.\n'
    'sections: 3-8 ARABIC main headings in order; "start" is the time of the paragraph where that '
    'section really begins, copied from the text, never invented.\n'
    'children: 0-4 ARABIC subheadings inside a section, each with its own "start" the same way.\n'
    'terms: every ENGLISH word written in ARABIC letters. Examples: روتاتور كاف -> rotator cuff ; '
    'امبينجمينت -> impingement ; سيندروم -> syndrome ; الكورتيزون -> cortisone.\n'
    'Second element MUST be Latin letters. Skip ordinary Arabic words (المريض، الاختبار، النهاردة).\n\n'
    'TEXT:\n'
)


WORKER_URL = os.environ.get("ROCKET_LLM_URL", "").strip()
WORKER_SECRET = os.environ.get("ROCKET_LLM_SECRET", "").strip()


def _worker_call(text, timeout=120):
    """The account's own Workers AI endpoint: no key, no outside service."""
    if not WORKER_URL:
        return None
    body = json.dumps({"text": text[:14000]}).encode()
    req = urllib.request.Request(WORKER_URL, data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          # Cloudflare blocks the bare urllib agent (error 1010)
                                          "User-Agent": "RocketBot/1.0",
                                          "x-llm-secret": WORKER_SECRET})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as exc:             # noqa: BLE001 - pollinations is next
        log.warning("workers-ai call failed: %s: %s", type(exc).__name__, str(exc)[:160])
        return None
    answer = data.get("answer")
    if isinstance(answer, dict):
        return answer
    if not isinstance(answer, str) or not answer.strip():
        log.warning("workers-ai answered nothing usable: %r", str(data)[:200])
        return None
    return _parse(answer)


def _parse(raw):
    text = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j <= i:
        log.warning("model answer had no JSON: %r", raw[:300])
        return None
    try:
        return json.loads(text[i:j + 1])
    except Exception as exc:             # noqa: BLE001 - a truncated answer is retried
        log.warning("model answer did not parse (%s): %r", exc, raw[:300])
        return None


def _post(text, timeout=90):
    """One chunk: the account's Workers AI first, then the free public endpoint."""
    answer = _worker_call(text)
    if answer is not None:
        return answer
    prompt = PROMPT + text[:4000]   # the free tier counts bytes, and Arabic is two
    body = json.dumps({"model": "openai",
                       "messages": [{"role": "system", "content": SYS},
                                    {"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(ENDPOINT, data=body,
                                 headers={"Content-Type": "application/json"})
    for _ in range(MAX_TRIES):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8", "replace"))
            t = d["choices"][0]["message"]["content"]
            parsed = _parse(t)
            if parsed is not None:
                return parsed
            return None
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:            # noqa: BLE001 - the code is the useful part
                pass
            log.warning("model HTTP %s headers=%s body=%s", e.code, dict(e.headers or {}), detail)
            if e.code in (402, 429):
                time.sleep(RATE_WAIT)
                continue
            time.sleep(4)
        except Exception as exc:         # noqa: BLE001 - a bad answer is not fatal
            log.warning("model call failed: %s: %s", type(exc).__name__, str(exc)[:200])
            time.sleep(4)
    return None


def _stamp(value):
    """The model's "mm:ss" (or "h:mm:ss", or a number) as seconds, or None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    match = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", text)
    if not match:
        return None
    first, second, third = match.groups()
    if third is None:
        return float(int(first) * 60 + int(second))
    return float(int(first) * 3600 + int(second) * 60 + int(third))


def _chunks(text):
    out, cur = [], ""
    for line in text.splitlines(True):
        if len(cur) + len(line) > CHUNK and cur:
            out.append(cur)
            cur = ""
        cur += line
    if cur.strip():
        out.append(cur)
    return out or [text]


def format_transcript(text):
    """-> {"title": str|None, "sections": [...], "terms": {arabic: english}}"""
    title, sections, terms = None, [], {}
    # a tiny first chunk (the file header) only makes the model invent a title
    chunks = [c for c in _chunks(text) if len(c.strip()) >= 400] or _chunks(text)
    for n, ch in enumerate(chunks):
        if n:
            time.sleep(RATE_WAIT)
        res = _post(ch)
        if not res:
            continue
        if not title and isinstance(res.get("title"), str):
            title = res["title"].strip()
        for s in res.get("sections") or []:
            if not isinstance(s, dict) or not s.get("title"):
                continue
            children = []
            for child in (s.get("children") or [])[:4]:
                if isinstance(child, dict) and child.get("title"):
                    children.append({"title": str(child["title"]).strip(),
                                     "start": _stamp(child.get("start"))})
                elif isinstance(child, str) and child.strip():
                    children.append({"title": child.strip(), "start": None})
            sections.append({"title": str(s["title"]).strip(),
                             "start": _stamp(s.get("start")),
                             "children": children})
            # the model sometimes hangs the term pairs off the section instead
            for pair in s.get("terms") or []:
                try:
                    a, e = str(pair[0]).strip(), str(pair[1]).strip()
                except Exception:
                    continue
                if (a and e and a != e and re.search(r"[\u0600-\u06FF]", a)
                        and not re.search(r"[\u0600-\u06FF]", e)):
                    terms.setdefault(a, e)
        for pair in res.get("terms") or []:
            try:
                a, e = str(pair[0]).strip(), str(pair[1]).strip()
            except Exception:
                continue
            if (a and e and a != e and re.search(r"[\u0600-\u06FF]", a)
                    and not re.search(r"[\u0600-\u06FF]", e)):
                terms[a] = e
    # every chunk contributes headings, and their start times are absolute, so
    # the outline covers the whole lecture instead of its first minutes
    sections.sort(key=lambda item: item.get("start") or 0.0)
    return {"title": title, "sections": sections[:16], "terms": terms}


if __name__ == "__main__":
    print(json.dumps(format_transcript(sys.stdin.read()), ensure_ascii=False, indent=1))
