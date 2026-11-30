"""Legal pages and GDPR data requests.

    GET  /privacy                    Privacy Policy
    GET  /terms                      Terms of Use
    GET  /cookies                    Cookie Policy + consent switch
    GET  /account-deletion           how to delete an account (Google Play
                                     "account deletion URL"); signed-in users
                                     can file a request from the page
    GET  /delete-account             → /account-deletion
    POST /api/account/data-requests  signed-in user files a delete / export /
                                     correct / object request

Requests land in the Firestore "data_requests" collection with status
"pending" and are handled by hand (GDPR: answer within one month).
"""
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from firebase_admin import firestore
from pydantic import BaseModel, Field

from infrastructure.auth_common import EXPIRES_IN, SESSION_COOKIE_NAME, get_current_user
from infrastructure.firebase_client import init_firestore
from infrastructure.routers.operator_auth import register_template_globals
from infrastructure.templates import templates

router = APIRouter(tags=["Legal"])
register_template_globals(templates)  # navbar role links in base.html
db = init_firestore()

REQUEST_LABELS = {
    "delete": "account deletion",
    "export": "data copy",
    "correct": "data correction",
    "object": "objection",
}


def _page(request: Request, template: str, active: str, user: Optional[dict], **extra):
    return templates.TemplateResponse(
        request, template, {"request": request, "user": user, "active": active, **extra},
    )


@router.get("/privacy")
async def privacy_page(request: Request, user: Optional[dict] = Depends(get_current_user)):
    return _page(request, "legal/privacy.html", "privacy", user)


@router.get("/terms")
async def terms_page(request: Request, user: Optional[dict] = Depends(get_current_user)):
    return _page(request, "legal/terms.html", "terms", user)


@router.get("/cookies")
async def cookies_page(request: Request, user: Optional[dict] = Depends(get_current_user)):
    return _page(
        request, "legal/cookies.html", "cookies", user,
        session_cookie_name=SESSION_COOKIE_NAME, session_days=EXPIRES_IN.days,
    )


@router.get("/account-deletion")
async def account_deletion_page(request: Request, user: Optional[dict] = Depends(get_current_user)):
    return _page(request, "legal/account_deletion.html", "deletion", user)


@router.get("/delete-account")
async def delete_account_alias():
    return RedirectResponse(url="/account-deletion", status_code=status.HTTP_301_MOVED_PERMANENTLY)


class DataRequestPayload(BaseModel):
    type: Literal["delete", "export", "correct", "object"]
    message: str = Field("", max_length=2000)


@router.post("/api/account/data-requests", status_code=status.HTTP_201_CREATED)
def create_data_request(payload: DataRequestPayload, user: Optional[dict] = Depends(get_current_user)):
    if not user or not user.get("uid"):
        raise HTTPException(status_code=401, detail="Please log in first.")
    uid = user["uid"]

    # One open request per type is enough — stops double-clicks and spam.
    open_same = (
        db.collection("data_requests")
        .where("uid", "==", uid)
        .where("type", "==", payload.type)
        .where("status", "==", "pending")
        .limit(1)
        .get()
    )
    label = REQUEST_LABELS[payload.type]
    if open_same:
        return {"message": f"You already have an open {label} request. We'll get back to you by email."}

    db.collection("data_requests").add({
        "uid": uid,
        "email": user.get("email", ""),
        "name": f"{user.get('firstname', '')} {user.get('lastname', '')}".strip(),
        "type": payload.type,
        "message": payload.message.strip(),
        "status": "pending",
        "createdAt": firestore.SERVER_TIMESTAMP,
    })
    return {"message": f"Your {label} request has been received. We'll reply to {user.get('email')} within 30 days."}
