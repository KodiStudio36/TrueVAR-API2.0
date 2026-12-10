"""Downloads page catalog (/dashboard/downloads).

Installers live in DOWNLOADS_DIR (<repo>/downloads, git-ignored: they are
far too big for git — copy them to the server by hand). Each file entry
matches a glob pattern and the HIGHEST version found is served, so updating
means dropping the newer installer into the folder (the old one can stay).

    audience "all" → every operator and viewer (dashboard:view)
    audience "tos" → TOS only (permission "downloads:restricted", which no
                     other role has — TOS is the wildcard)

Store links for TrueVAR PE come from Firestore config/eu.truevar.pe (the
same doc the app's forced-update check reads — see
scripts/app_update_config.py), so setting the App Store URL there makes
it show up here too.
"""
import re
from pathlib import Path
from typing import Optional

DOWNLOADS_DIR = Path(__file__).resolve().parent.parent / "downloads"
RESTRICTED_PERMISSION = "downloads:restricted"
PE_PACKAGE = "eu.truevar.pe"
PLAY_URL = f"https://play.google.com/store/apps/details?id={PE_PACKAGE}"

CATALOG = [
    {
        "id": "truevar-lite", "audience": "all", "kind": "file",
        "title": "TrueVAR Lite", "platform": "Windows",
        "pattern": "TrueVAR-Lite-Setup-*.exe",
    },
    {
        "id": "truevar-pe-android", "audience": "all", "kind": "store",
        "title": "TrueVAR PE", "platform": "Android", "store": "android",
        "button": "Google Play",
    },
    {
        "id": "truevar-pe-ios", "audience": "all", "kind": "store",
        "title": "TrueVAR PE", "platform": "iPhone & iPad", "store": "ios",
        "button": "App Store",
    },
    {
        "id": "daedo-gen3", "audience": "tos", "kind": "file",
        "title": "DAEDO TkStrike Gen3", "platform": "Windows",
        "pattern": "Daedo TkStrike Gen3-*.exe",
    },
    {
        "id": "daedo-gen2", "audience": "tos", "kind": "file",
        "title": "DAEDO TkStrike Gen2", "platform": "Windows",
        "pattern": "Daedo TkStrike Gen2-*.exe",
    },
    {
        "id": "kpnp", "audience": "tos", "kind": "file",
        "title": "KPNP", "platform": "Windows",
        "pattern": "KPNP*.exe",
    },
]


def _version_key(name: str):
    """'TrueVAR-Lite-Setup-0.10.2.exe' → (0, 10, 2): numeric, so 0.10 > 0.9."""
    m = re.search(r"(\d+(?:\.\d+)+)", name)
    return tuple(int(p) for p in m.group(1).split(".")) if m else ()


def _version_text(name: str) -> Optional[str]:
    m = re.search(r"(\d+(?:\.\d+)+)", name)
    return m.group(1) if m else None


def latest_file(pattern: str) -> Optional[Path]:
    if not DOWNLOADS_DIR.is_dir():
        return None
    files = [p for p in DOWNLOADS_DIR.glob(pattern) if p.is_file()]
    return max(files, key=lambda p: (_version_key(p.name), p.stat().st_mtime)) if files else None


def _size_text(n: int) -> str:
    return f"{n / 1024 / 1024:.0f} MB" if n >= 1024 * 1024 else f"{max(1, n // 1024)} kB"


def _store_urls(db) -> dict:
    urls = {"android": PLAY_URL, "ios": ""}
    try:
        snap = db.collection("config").document(PE_PACKAGE).get()
        data = snap.to_dict() or {} if snap.exists else {}
        for platform in ("android", "ios"):
            url = ((data.get(platform) or {}).get("storeUrl") or "").strip()
            if url:
                urls[platform] = url
    except Exception:
        pass  # Firestore unreachable — fall back to the known Play link
    return urls


def catalog_for(can_restricted: bool, db) -> dict:
    """{"all": [...], "tos": [...]} — "tos" stays empty for everyone but TOS.
    Each item gets "available", and "version"/"size"/"filename" or "url"."""
    store = _store_urls(db)
    out = {"all": [], "tos": []}
    for entry in CATALOG:
        if entry["audience"] == "tos" and not can_restricted:
            continue
        item = dict(entry)
        if entry["kind"] == "file":
            f = latest_file(entry["pattern"])
            item["available"] = f is not None
            if f:
                item.update(filename=f.name, version=_version_text(f.name), size=_size_text(f.stat().st_size))
        else:
            item["url"] = store.get(entry["store"], "")
            item["available"] = bool(item["url"])
        out[entry["audience"]].append(item)
    return out


def find_entry(item_id: str) -> Optional[dict]:
    return next((e for e in CATALOG if e["id"] == item_id and e["kind"] == "file"), None)
