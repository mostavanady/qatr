"""Configuration for قَطْر / Train.

Every value comes from the environment (GitHub secrets, a Cloudflare Worker
variable, or a local .env). The display name lives here and nowhere else.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

NAME_AR = os.environ.get("BOT_NAME_AR") or "قَطْر"
NAME_EN = os.environ.get("BOT_NAME_EN") or "Train"
DISPLAY_NAME = f"{NAME_EN} | {NAME_AR}"

DEFAULT_TERMS = Path(__file__).resolve().parent.parent / "data" / "medical_terms.json"

# Telegram's cloud Bot API refuses getFile above this, which is why the bot asks
# for compressed audio (two hours of speech fits in ~14 MB at 16 kbps opus).
BOT_API_DOWNLOAD_LIMIT_MB = 20


class ConfigError(RuntimeError):
    pass


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


@dataclass
class Config:
    bot_token: str
    # Engines, in the order they are tried when the previous one is spent.
    gemini_api_key: str = ""
    groq_api_key: str = ""
    cf_account_id: str = ""
    cf_api_token: str = ""
    engine: str = "gemini"                 # gemini | groq | cloudflare | whisper | tinyasr
    transcribe_model: str = "gemini-3.1-flash-lite"
    summary_model: str = "gemini-3.8-flash"
    repair_model: str = "gemini-3.5-flash"      # 3.8-flash answers 429 on this key; 3.5-flash works
    stage2_model: str = "gemini-2.5-flash"      # STAGE2_MODEL: it fixes the terms, the lite one does not
    stage2_provider: str = "gemini"             # STAGE2_PROVIDER: gemini | cf
    stage2_clean: bool = True                   # a guarded cleaning pass after the terms
    # Queue storage
    d1_account_id: str = ""
    d1_database_id: str = ""
    d1_api_token: str = ""
    kv_namespace_id: str = ""
    sqlite_path: Path = Path("/tmp/qatr/jobs.db")
    # Pipeline
    work_dir: Path = Path("/tmp/qatr")
    terms_file: Path = DEFAULT_TERMS
    max_minutes: int = 0        # 0 = no cap: a lecture of any length is split into parts
    max_file_mb: int = BOT_API_DOWNLOAD_LIMIT_MB
    chunk_seconds: int = 300         # 5-minute pieces: two tries stay under the free token limit: short enough that a model never truncates one
    keep_audio: bool = False
    # Delivery
    output_formats: tuple[str, ...] = ("txt", "srt", "docx", "pdf")
    webhook_secret: str = ""
    public_base_url: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        token = _env("TELEGRAM_BOT_TOKEN")
        if not token:
            raise ConfigError("TELEGRAM_BOT_TOKEN مش موجود")
        engine = (_env("ENGINE", "gemini") or "gemini").lower()
        keys = {
            "gemini": _env("GEMINI_API_KEY"),
            "groq": _env("GROQ_API_KEY"),
            "cloudflare": _env("CF_API_TOKEN"),
            "whisper": "local",
            "tinyasr": "local",
        }
        if engine in keys and not keys[engine]:
            raise ConfigError(f"ENGINE={engine} محتاج مفتاحه ({engine.upper()}_API_KEY)")
        work = Path(_env("WORK_DIR", "/tmp/qatr")).expanduser()
        return cls(
            bot_token=token,
            gemini_api_key=_env("GEMINI_API_KEY"),
            groq_api_key=_env("GROQ_API_KEY"),
            cf_account_id=_env("CF_ACCOUNT_ID"),
            cf_api_token=_env("CF_API_TOKEN"),
            engine=engine,
            transcribe_model=_env("TRANSCRIBE_MODEL", "gemini-3.1-flash-lite"),
            summary_model=_env("SUMMARY_MODEL", "gemini-3.8-flash"),
            repair_model=_env("REPAIR_MODEL", "gemini-3.5-flash"),
            stage2_model=_env("STAGE2_MODEL", "gemini-2.5-flash"),
            stage2_provider=(_env("STAGE2_PROVIDER", "gemini") or "gemini").lower(),
            stage2_clean=_env("STAGE2_CLEAN", "1") not in ("0", "false", "False"),
            d1_account_id=_env("D1_ACCOUNT_ID"),
            d1_database_id=_env("D1_DATABASE_ID"),
            d1_api_token=_env("D1_API_TOKEN"),
            kv_namespace_id=_env("KV_NAMESPACE_ID"),
            sqlite_path=Path(_env("SQLITE_PATH", str(work / "jobs.db"))),
            work_dir=work,
            terms_file=Path(_env("TERMS_FILE", str(DEFAULT_TERMS))),
            max_minutes=max(0, _env_int("MAX_MINUTES", 0)),
            max_file_mb=max(BOT_API_DOWNLOAD_LIMIT_MB, _env_int("MAX_FILE_MB", BOT_API_DOWNLOAD_LIMIT_MB)),
            chunk_seconds=min(600, max(180, _env_int("CHUNK_SECONDS", 300))),
            keep_audio=_env("KEEP_AUDIO", "0") in ("1", "true", "yes"),
            output_formats=tuple(
                f.strip() for f in _env("OUTPUT_FORMATS", "txt,srt,docx,pdf").split(",") if f.strip()
            ),
            webhook_secret=_env("WEBHOOK_SECRET"),
            public_base_url=_env("PUBLIC_BASE_URL"),
        )

    @property
    def uses_kv(self) -> bool:
        return bool(self.cf_account_id and self.kv_namespace_id and self.cf_api_token)

    @property
    def uses_d1(self) -> bool:
        return bool(self.d1_account_id and self.d1_database_id and self.d1_api_token)

    def terms(self) -> list[str]:
        from .terms import Vocabulary

        return Vocabulary.load(self.terms_file).english
