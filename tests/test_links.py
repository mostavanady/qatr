"""Link handling: what people paste must become a direct download."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from qatr.links import direct_urls, drive_id, is_drive_folder, looks_like_link  # noqa: E402

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS  " if ok else "FAIL  ") + name + (f"   [{detail}]" if detail and not ok else ""))
    if not ok:
        FAILED.append(name)


def main() -> int:
    folder = "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrStUv"
    check("a folder link is recognised", is_drive_folder(folder))
    check("a folder link yields no direct url", direct_urls(folder) == [], str(direct_urls(folder)))

    view = "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUv/view?usp=sharing"
    check("drive id is extracted", drive_id(view) == "1AbCdEfGhIjKlMnOpQrStUv", str(drive_id(view)))
    candidates = direct_urls(view)
    check("drive download url is built", any("drive.usercontent.google.com/download" in c for c in candidates),
          str(candidates))
    check("drive id survives in the direct url", all("1AbCdEfGhIjKlMnOpQrStUv" in c for c in candidates))

    open_link = "https://drive.google.com/open?id=1AbCdEfGhIjKlMnOpQrStUv"
    check("open?id form works", any("1AbCdEfGhIjKlMnOpQrStUv" in c for c in direct_urls(open_link)))

    dropbox = "https://www.dropbox.com/s/abc123/lecture.mp3?dl=0"
    candidates = direct_urls(dropbox)
    check("dropbox becomes a direct download", any(c.endswith("dl=1") for c in candidates), str(candidates))
    check("dropbox uses the download host", any("dl.dropboxusercontent.com" in c for c in candidates),
          str(candidates))

    onedrive = "https://1drv.ms/u/s!AbCdEf"
    check("onedrive gets download=1", direct_urls(onedrive)[0].endswith("?download=1"), str(direct_urls(onedrive)))

    plain = "https://example.com/lecture.m4a"
    check("a plain link is passed through", direct_urls(plain) == [plain])

    check("a url is recognised as a link", looks_like_link("https://x.y/z"))
    check("plain text is not a link", not looks_like_link("ابعت المحاضرة"))

    if FAILED:
        print(f"\n{len(FAILED)} check(s) failed: {FAILED}")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
