#!/usr/bin/env python3
"""Keyless free-LLM formatting for the Rocket bot (tested 2026-12-28).

One call per chunk returns Arabic title + section outline + English-term map.
Endpoint: https://text.pollinations.ai/openai  (OpenAI-compatible, anonymous tier)
Free tier: 1 reply / 45 s / network -> space calls, retry on 402/429.
Everything degrades to {} on failure; the caller must fall back to local heuristics.
"""
import json, re, sys, time, urllib.request, urllib.error

ENDPOINT = "https://text.pollinations.ai/openai"
RATE_WAIT = 48
MAX_TRIES = 3
CHUNK = 6000

SYS = "You reply only with JSON."

PROMPT = (
    'The text is an Arabic transcript of a medical lecture.\n'
    'Return JSON only, exactly: {"title":"...","sections":[{"title":"...","children":["..."]}],'
    '"terms":[["<arabic as in text>","<english latin>"]]}\n\n'
    'title: short ARABIC title for the lecture.\n'
    'sections: 3-8 ARABIC main headings in order, each with 0-4 ARABIC subheadings.\n'
    'terms: every ENGLISH word written in ARABIC letters. Examples: روتاتور كاف -> rotator cuff ; '
    'امبينجمينت -> impingement ; سيندروم -> syndrome ; الكورتيزون -> cortisone.\n'
    'Second element MUST be Latin letters. Skip ordinary Arabic words (المريض، الاختبار، النهاردة).\n\n'
    'TEXT:\n'
)


def _post(prompt, timeout=90):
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
            t = re.sub(r"^```(?:json)?|```$", "", t.strip(), flags=re.M).strip()
            i, j = t.find("{"), t.rfind("}")
            return json.loads(t[i:j + 1])
        except urllib.error.HTTPError as e:
            if e.code in (402, 429):
                time.sleep(RATE_WAIT)
                continue
            time.sleep(4)
        except Exception:
            time.sleep(4)
    return None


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
    chunks = _chunks(text)
    for n, ch in enumerate(chunks):
        if n:
            time.sleep(RATE_WAIT)
        res = _post(PROMPT + ch)
        if not res:
            continue
        if not title and isinstance(res.get("title"), str):
            title = res["title"].strip()
        for s in res.get("sections") or []:
            if isinstance(s, dict) and s.get("title"):
                sections.append({"title": str(s["title"]).strip(),
                                 "children": [str(c).strip() for c in (s.get("children") or [])][:4]})
        for pair in res.get("terms") or []:
            try:
                a, e = str(pair[0]).strip(), str(pair[1]).strip()
            except Exception:
                continue
            if a and e and not re.search(r"[\u0600-\u06FF]", e):
                terms[a] = e
    return {"title": title, "sections": sections[:8], "terms": terms}


if __name__ == "__main__":
    print(json.dumps(format_transcript(sys.stdin.read()), ensure_ascii=False, indent=1))
