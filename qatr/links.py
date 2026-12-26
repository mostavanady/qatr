"""Turn the link a person actually pastes into a direct download URL.

People share recordings from Google Drive, Dropbox and OneDrive, and those
share links open a web page, not the file. Each of them has a predictable way
to ask for the bytes instead, which is what this module produces. Nothing here
needs an API key: a link that is shared with "anyone with the link" downloads
over plain HTTP.
"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, quote, urlparse, urlunparse

_DRIVE_FILE = re.compile(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:export=download&)?id=)([\w-]{10,})")
_DRIVE_FOLDER = re.compile(r"drive\.google\.com/drive/(?:u/\d+/)?folders/")
_DOCS_EXPORT = re.compile(r"docs\.google\.com/(document|spreadsheet|presentation)/d/([\w-]{10,})")
_ONEDRIVE = re.compile(r"(1drv\.ms|onedrive\.live\.com|1drv\.com)", re.I)

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"


def drive_id(url: str) -> str | None:
    match = _DRIVE_FILE.search(url)
    if match:
        return match.group(1)
    parsed = urlparse(url)
    if "drive.google.com" in parsed.netloc or "drive.usercontent.google.com" in parsed.netloc:
        value = parse_qs(parsed.query).get("id")
        if value and re.fullmatch(r"[\w-]{10,}", value[0]):
            return value[0]
    return None


def is_drive_folder(url: str) -> bool:
    return bool(_DRIVE_FOLDER.search(url))


def is_share_page(url: str) -> bool:
    """True for a link that opens a web page rather than the file itself."""
    host = urlparse(url).netloc.lower()
    return any(part in host for part in (
        "drive.google.com", "docs.google.com", "dropbox.com", "1drv.ms",
        "onedrive.live.com", "sharepoint.com",
    ))


def direct_urls(url: str) -> list[str]:
    """Candidate direct-download URLs for a share link, best first."""
    url = url.strip()
    if _DRIVE_FOLDER.search(url):
        return []                                  # a folder is not a file
    identifier = drive_id(url)
    if identifier:
        return [
            f"https://drive.usercontent.google.com/download?id={identifier}&export=download&confirm=t",
            f"https://drive.google.com/uc?export=download&id={identifier}&confirm=t",
            f"https://drive.google.com/uc?export=download&id={identifier}",
        ]

    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if "dropbox.com" in host:
        query = parse_qs(parsed.query)
        if "/scl/fi/" in parsed.path or "/s/" in parsed.path:
            query.pop("dl", None)
            pairs = "&".join(f"{k}={quote(v[0])}" for k, v in query.items() if v)
            return [
                urlunparse(parsed._replace(query=(pairs + "&dl=1") if pairs else "dl=1",
                                           netloc="dl.dropboxusercontent.com")),
                urlunparse(parsed._replace(query=(pairs + "&dl=1") if pairs else "dl=1")),
            ]
        return [url + ("&dl=1" if parsed.query else "?dl=1")]

    if _ONEDRIVE.search(host):
        return [url + ("&download=1" if parsed.query else "?download=1")]

    return [url]


def looks_like_link(text: str) -> bool:
    return bool(re.match(r"^https?://\S+$", text.strip()))
