"""Tournament documents — see infrastructure/tournament_documents.py.

    GET    /api/tournaments/{tid}/documents            list (operators)
    POST   /api/tournaments/{tid}/documents            upload, multipart:
                                                        file, name?, source?
    PUT    /api/tournaments/{tid}/documents/order      reorder, JSON {"ids": [...]}
    DELETE /api/tournaments/{tid}/documents/{docId}    remove file + record
    GET    /tournaments/{tid}/documents/{docId}        download — logged-in
                                                        users only, else → /login

Uploading / removing needs "documents:manage" (TOS, and TCO / TOO on the
tournaments they're assigned to). The poomsae draw, bracket builder and
live queue post their generated PDFs here with source=poomsae_draw /
brackets / results, after the operator confirms.
"""
import unicodedata
from typing import List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel

from infrastructure.auth_common import get_current_user
from infrastructure.firebase_client import init_firestore
from infrastructure import tournament_documents as docs
from infrastructure.routers.operator_auth import require_operator

documents_router = APIRouter(tags=["Documents"])


def _tournament_exists(tournament_id: str) -> bool:
    return init_firestore().collection("tournaments").document(tournament_id).get().exists


@documents_router.get("/api/tournaments/{tournament_id}/documents",
                      dependencies=[Depends(require_operator("tournament:view"))])
def list_tournament_documents(tournament_id: str):
    return {"documents": docs.list_documents(tournament_id)}


@documents_router.post("/api/tournaments/{tournament_id}/documents", status_code=201,
                       dependencies=[Depends(require_operator("documents:manage"))])
async def upload_tournament_document(
    tournament_id: str,
    file: UploadFile = File(...),
    name: str = Form(""),
    source: str = Form("upload"),
    part: int = Form(1),
    user: Optional[dict] = Depends(get_current_user),
):
    if not await run_in_threadpool(_tournament_exists, tournament_id):
        raise HTTPException(status_code=404, detail="Tournament not found")
    data = await file.read(docs.MAX_BYTES + 1)
    try:
        saved = await run_in_threadpool(
            lambda: docs.save_document(tournament_id, data=data, file_name=file.filename or "",
                                       name=name, source=source, part=part, user=user))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return saved


class DocumentOrder(BaseModel):
    ids: List[str]


@documents_router.put("/api/tournaments/{tournament_id}/documents/order",
                      dependencies=[Depends(require_operator("documents:manage"))])
def reorder_tournament_documents(tournament_id: str, body: DocumentOrder):
    if len(body.ids) > 200:
        raise HTTPException(status_code=400, detail="Too many documents.")
    return {"ordered": docs.reorder_documents(tournament_id, body.ids)}


@documents_router.delete("/api/tournaments/{tournament_id}/documents/{doc_id}",
                         dependencies=[Depends(require_operator("documents:manage"))])
def delete_tournament_document(tournament_id: str, doc_id: str):
    if not docs.delete_document(tournament_id, doc_id):
        raise HTTPException(status_code=404, detail="Document not found")
    return {"deleted": doc_id}


@documents_router.get("/tournaments/{tournament_id}/documents/{doc_id}")
def download_tournament_document(
    tournament_id: str,
    doc_id: str,
    request: Request,
    user: Optional[dict] = Depends(get_current_user),
):
    if not user or not user.get("uid"):
        back =f"/tournaments/{tournament_id}#documents"
        return RedirectResponse("/login?next=" + quote(back, safe=""), status_code=303)
    record = docs.get_document(tournament_id, doc_id)
    if not record or not record.get("path"):
        raise HTTPException(status_code=404, detail="Document not found")
    try:
        data = docs.read_file(record)
    except Exception:
        raise HTTPException(status_code=404, detail="The file is missing from storage.")
    file_name = record.get("fileName") or "document"
    # Plain filename= must be latin-1-safe for the header; filename* carries the real UTF-8 name.
    ascii_name = (
        unicodedata.normalize("NFKD", file_name).encode("ascii", "ignore").decode("ascii")
        .replace('"', "").replace("\\", "").replace("\r", "").replace("\n", "")
    ) or "document"
    return Response(
        content=data,
        media_type=record.get("contentType") or "application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(file_name, safe='')}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
