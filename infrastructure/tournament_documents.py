"""Tournament documents: files attached to a tournament, kept in Firebase
Storage and listed on the public tournament page.

    gs://<bucket>/tournaments/{tid}/documents/{docId}/{fileName}   the file
    tournaments/{tid}/documents/{docId}                            its record
        name          display name ("Poomsae draw")
        fileName      stored file name ("open_2026_poomsae_draw.pdf")
        path          object path in the bucket
        contentType, size (bytes), kind ("PDF", "XLSX", …)
        source        "upload" | "poomsae_draw" | "brackets" | "results"
        uploadedAt, uploadedBy (uid), uploadedByName
        order         position set by an operator on the dashboard (optional;
                      documents without one follow the ordered ones)

Generated files (source != "upload") use the fixed id "auto-<source>"
("auto-<source>-2", … when one set is several PDFs), so
publishing a new poomsae draw / bracket set / result set REPLACES the
previous one instead of piling up copies.

Only logged-in users can download (GET /tournaments/{tid}/documents/{id});
the bucket itself stays private: the Admin SDK reads it server-side.
"""
from __future__ import annotations

import os
import re
import unicodedata
from typing import Optional

from firebase_admin import firestore, storage

from infrastructure.firebase_client import init_firestore

BUCKET = os.getenv("FIREBASE_STORAGE_BUCKET") or "easytkd.firebasestorage.app"
MAX_BYTES = 25 * 1024 * 1024

# Generated documents: source → default display name.
AUTO_SOURCES = {
    "poomsae_draw": "Poomsae draw",
    "brackets": "Brackets",
    "results": "Results",
}

ALLOWED_TYPES = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv",
    "txt": "text/plain",
}


def _db():
    return init_firestore()


def _bucket():
    init_firestore()  # makes sure the Firebase app exists
    return storage.bucket(BUCKET)


def _col(tournament_id: str):
    return _db().collection("tournaments").document(tournament_id).collection("documents")


def extension(file_name: str) -> str:
    return file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""


def safe_file_name(file_name: str) -> str:
    """ASCII-only, no path parts: 'Rozpis súťaže.pdf' → 'Rozpis_sutaze.pdf'."""
    base = os.path.basename((file_name or "").replace("\\", "/"))
    base = unicodedata.normalize("NFD", base).encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or "file"
    return base[-120:]


def size_label(size) -> str:
    if not isinstance(size, (int, float)) or size <= 0:
        return ""
    return f"{size / 1_048_576:.1f} MB" if size >= 1_048_576 else f"{max(1, round(size / 1024))} KB"


def list_documents(tournament_id: str) -> list:
    """Records in the operator's order (the "order" field). Ones without an
    order come after: generated ones first (draw, brackets, results), then
    uploads newest first."""
    try:
        snaps = list(_col(tournament_id).stream())
    except Exception:
        return []
    order = list(AUTO_SOURCES)
    out = []
    for s in snaps:
        d = s.to_dict() or {}
        uploaded = d.get("uploadedAt")
        out.append({
            "id": s.id,
            "name": d.get("name") or d.get("fileName") or "Document",
            "fileName": d.get("fileName") or "",
            "kind": (d.get("kind") or "FILE")[:4],
            "size": size_label(d.get("size")),
            "source": d.get("source") or "upload",
            "auto": (d.get("source") or "upload") != "upload",
            "uploadedAt": uploaded.isoformat() if hasattr(uploaded, "isoformat") else "",
            "uploadedByName": d.get("uploadedByName") or "",
            "_ts": uploaded.timestamp() if hasattr(uploaded, "timestamp") else 0,
            "_order": d.get("order") if isinstance(d.get("order"), (int, float)) else None,
        })
    out.sort(key=lambda d: (
        d["_order"] is None,
        d["_order"] or 0,
        order.index(d["source"]) if d["source"] in order else len(order),
        d["id"] if d["auto"] else "",   # auto-results before auto-results-2
        -d["_ts"],
    ))
    for d in out:
        d.pop("_ts")
        d.pop("_order")
    return out


def reorder_documents(tournament_id: str, ids: list) -> int:
    """Stores the operator's order: ids[i] gets order i. Ids that don't
    exist are skipped; documents left out keep no order (they follow)."""
    col = _col(tournament_id)
    existing = {s.id for s in col.stream()}
    batch = _db().batch()
    n = 0
    for doc_id in ids:
        if doc_id in existing:
            batch.update(col.document(doc_id), {"order": n})
            n += 1
    for doc_id in existing - set(ids):
        batch.update(col.document(doc_id), {"order": firestore.DELETE_FIELD})
    batch.commit()
    return n


def save_document(tournament_id: str, *, data: bytes, file_name: str, name: str = "",
                  source: str = "upload", part: int = 1, user: Optional[dict] = None) -> dict:
    """Uploads the bytes and writes the record. Raises ValueError on bad input."""
    if not data:
        raise ValueError("The file is empty.")
    if len(data) > MAX_BYTES:
        raise ValueError(f"The file is larger than {MAX_BYTES // 1_048_576} MB.")
    if source != "upload" and source not in AUTO_SOURCES:
        raise ValueError("Unknown document source.")
    clean = safe_file_name(file_name)
    ext = extension(clean)
    if ext not in ALLOWED_TYPES:
        raise ValueError("Allowed files: " + ", ".join(sorted(ALLOWED_TYPES)).upper() + ".")
    name = (name or "").strip()[:150] or (
        AUTO_SOURCES.get(source) or os.path.splitext(os.path.basename(file_name or clean))[0] or clean)

    col = _col(tournament_id)
    part = max(1, min(int(part or 1), 9))
    if source == "upload":
        ref = col.document()
    else:
        ref = col.document(f"auto-{source}" if part == 1 else f"auto-{source}-{part}")
        if part == 1:
            _drop_extra_parts(tournament_id, source)
    old = ref.get()
    old_data = (old.to_dict() or {}) if old.exists else {}
    old_path = old_data.get("path")

    path = f"tournaments/{tournament_id}/documents/{ref.id}/{clean}"
    blob = _bucket().blob(path)
    blob.cache_control = "private, max-age=0"
    blob.upload_from_string(data, content_type=ALLOWED_TYPES[ext])

    user = user or {}
    record = {
        "name": name,
        "fileName": clean,
        "path": path,
        "contentType": ALLOWED_TYPES[ext],
        "size": len(data),
        "kind": ext.upper()[:4],
        "source": source,
        "uploadedAt": firestore.SERVER_TIMESTAMP,
        "uploadedBy": user.get("uid") or "",
        "uploadedByName": " ".join(p for p in (user.get("firstname"), user.get("lastname")) if p) or user.get("email") or "",
    }
    if isinstance(old_data.get("order"), (int, float)):
        record["order"] = old_data["order"]  # a republished file keeps its place
    ref.set(record)
    if old_path and old_path != path:
        _delete_blob(old_path)
    return {"id": ref.id, "name": name, "fileName": clean, "replaced": bool(old.exists)}


def _drop_extra_parts(tournament_id: str, source: str) -> None:
    """A generated set can be several PDFs (auto-results, auto-results-2, …);
    part 1 of a new set clears the old set's extra parts."""
    for n in range(2, 10):
        delete_document(tournament_id, f"auto-{source}-{n}")


def get_document(tournament_id: str, doc_id: str) -> Optional[dict]:
    snap = _col(tournament_id).document(doc_id).get()
    return snap.to_dict() if snap.exists else None


def read_file(record: dict) -> bytes:
    return _bucket().blob(record["path"]).download_as_bytes()


def _delete_blob(path: str) -> None:
    try:
        _bucket().blob(path).delete()
    except Exception:
        pass  # already gone


def delete_document(tournament_id: str, doc_id: str) -> bool:
    ref = _col(tournament_id).document(doc_id)
    snap = ref.get()
    if not snap.exists:
        return False
    path = (snap.to_dict() or {}).get("path")
    if path:
        _delete_blob(path)
    ref.delete()
    return True


def delete_all_files(tournament_id: str) -> int:
    """Storage side of deleting a tournament (the records go with its subcollections)."""
    try:
        blobs = list(_bucket().list_blobs(prefix=f"tournaments/{tournament_id}/documents/"))
    except Exception:
        return 0
    for b in blobs:
        try:
            b.delete()
        except Exception:
            pass
    return len(blobs)
