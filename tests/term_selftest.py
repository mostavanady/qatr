"""The real term pass on a two-line sample: proves the fallback chain answers.

Run from a workflow that has GEMINI_API_KEY, so a dead or exhausted model shows
up here instead of on a student's lecture.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "selftest")

from qatr.config import Config
from qatr import termsfix


def main() -> int:
    cfg = Config.from_env()
    sample = ("النهاردة هنتكلم عن الديزيز بتاع الجهاز التنفسي والكوزيس بتاعه. "
              "الميجر المهم هنا هو الـ chest X-ray.")
    out, applied, stats = termsfix.fix_terms(sample, cfg)
    print("STATS", stats)
    print("APPLIED", applied)
    print("OUT", out[:300])
    return 0 if applied else 1


if __name__ == "__main__":
    raise SystemExit(main())
