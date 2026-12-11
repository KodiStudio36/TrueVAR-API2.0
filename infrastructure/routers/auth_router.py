from datetime import timedelta, datetime, timezone
from typing import Optional


from fastapi import APIRouter, Request, Response, HTTPException, Depends, status
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from firebase_admin import auth, firestore

from adapters.database.firebase_tournament_repository import FirebaseTournamentRepository
from infrastructure.firebase_client import init_firestore
from infrastructure.captcha import turnstile_site_key
from infrastructure.auth_common import EXPIRES_IN, SESSION_COOKIE_NAME, create_session_jwt, get_admin_club_id, get_current_user, get_user_roles, safe_next
from infrastructure.routers.operator_auth import register_template_globals
from infrastructure.public_tournament import build_ics, build_public_view
from usecases.tournament_usecase import GetAllTournamentsUseCase, GetTournamentUseCase
from usecases.tournament_archive import build_series

router = APIRouter(tags=["Auth & Showcase"])
templates = Jinja2Templates(directory="templates")
register_template_globals(templates)  
db = init_firestore()


# ── SCHEMAS ───────────────────────────────────────────────────────────────────

class GoogleAuthRequest(BaseModel):
    idToken: str
    inviteToken: Optional[str] = None
    next: Optional[str] = None  # page to go back to after logging in

class CompleteProfileRequest(BaseModel):
    idToken: str
    firstname: str
    lastname: str
    birthday: str
    inviteToken: Optional[str] = None
    next: Optional[str] = None


# ── JWT SESSION HELPERS ────────────────────────────────────────────────────────


def get_tournament_repo() -> FirebaseTournamentRepository:
    db = init_firestore()
    return FirebaseTournamentRepository(db)


# ── INVITE TOKEN CONSUMER ─────────────────────────────────────────────────────

def consume_invite_token(uid: str, token_str: str) -> Optional[dict]:
    """Validates token, grants Firestore permissions, sets Firebase Custom Claims, and deletes token."""
    if not token_str:
        return None

    token_ref = db.collection("permission_tokens").document(token_str)
    token_doc = token_ref.get()

    if not token_doc.exists:
        raise HTTPException(status_code=400, detail="Invalid or expired invite token.")

    token_data = token_doc.to_dict()

    # Expiration check
    expires_at = token_data.get("expiresAt")
    if expires_at:
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))

        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)

        if datetime.now(timezone.utc) > expires_at:
            token_ref.delete()
            raise HTTPException(status_code=400, detail="Invite token has expired.")

    club_id = token_data.get("clubId")
    role = token_data.get("role", "USER")
    perm_doc_id = f"{uid}_{club_id}"

    # ── Single-club-admin constraint ───────────────────────────────────
    # An account may hold the ADMIN role in at most one club. Re-consuming
    # an ADMIN invite for a club the user already administers is fine
    # (idempotent); an ADMIN invite for a *different* club is rejected.
    # Non-admin roles (e.g. COACH) are unaffected — a user can still
    # belong to multiple clubs, just not administer more than one.
    if role == "ADMIN":
        existing_docs = db.collection("user_permissions").where("uid", "==", uid).stream()
        for doc in existing_docs:
            data = doc.to_dict()
            if data.get("role") == "ADMIN" and data.get("clubId") != club_id:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"This account already administers another club "
                        f"({data.get('clubName') or data.get('clubId')}). "
                        f"An account can only be ADMIN of one club at a time."
                    ),
                )

    # 1. Store persistent permissions record in Firestore
    db.collection("user_permissions").document(perm_doc_id).set({
        "uid": uid,
        "clubId": club_id,
        "clubName": token_data.get("clubName", ""),
        "role": role,
        "permissions": token_data.get("permissions", []),
        "grantedAt": firestore.SERVER_TIMESTAMP
    }, merge=True)

    # 2. Update Firebase Auth Custom Claims for external parity
    user = auth.get_user(uid)
    existing_claims = user.custom_claims or {}
    roles = existing_claims.get("roles", {})
    roles[club_id] = role
    existing_claims["roles"] = roles
    auth.set_custom_user_claims(uid, existing_claims)

    # 3. Delete consumed token
    token_ref.delete()

    return token_data


# ── API ENDPOINTS ─────────────────────────────────────────────────────────────

@router.post("/api/auth/google")
async def google_auth_check(payload: GoogleAuthRequest, response: Response):
    try:
        # 1. Verify Google ID token using Firebase Auth
        decoded = auth.verify_id_token(payload.idToken)
        uid = decoded.get("uid")
        email = decoded.get("email", "")

        # 2. Consume invite token if present
        if payload.inviteToken:
            consume_invite_token(uid, payload.inviteToken)

        # 3. Check if user profile exists in Firestore
        user_doc = db.collection("users").document(uid).get()

        if user_doc.exists:
            user_data = user_doc.to_dict()
            roles = get_user_roles(uid)

            # 4. Mint local App JWT containing profile + roles
            jwt_payload = {
                "uid": uid,
                "email": email,
                "firstname": user_data.get("firstname", ""),
                "lastname": user_data.get("lastname", ""),
                "photoUrl": user_data.get("photoUrl", ""),
                "roles": roles,
            }
            session_token = create_session_jwt(jwt_payload, EXPIRES_IN)

            response.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=session_token,
                max_age=int(EXPIRES_IN.total_seconds()),
                httponly=True,
                secure=False,  # Set to True in production with HTTPS
                samesite="lax",
            )
            return {"exists": True, "redirectUrl": safe_next(payload.next)}
        else:
            return {"exists": False, "redirectUrl": "/register"}

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Authentication failed: {str(e)}")


@router.post("/api/auth/complete-profile")
async def complete_profile(payload: CompleteProfileRequest, response: Response):
    try:
        # 1. Verify Google ID token
        decoded = auth.verify_id_token(payload.idToken)
        uid = decoded.get("uid")
        email = decoded.get("email")
        photo_url = decoded.get("picture", "")
        firstname = payload.firstname.strip()
        lastname = payload.lastname.strip()

        # 2. Save profile in Firestore
        db.collection("users").document(uid).set({
            "email": email,
            "photoUrl": photo_url,
            "firstname": firstname,
            "lastname": lastname,
            "birthday": payload.birthday,
            "createdAt": firestore.SERVER_TIMESTAMP
        })

        # 3. Consume invite token if provided
        if payload.inviteToken:
            consume_invite_token(uid, payload.inviteToken)

        # 4. Fetch fresh roles map
        roles = get_user_roles(uid)

        # 5. Mint local App JWT with complete details
        jwt_payload = {
            "uid": uid,
            "email": email,
            "firstname": firstname,
            "lastname": lastname,
            "photoUrl": photo_url,
            "roles": roles,
        }
        session_token = create_session_jwt(jwt_payload, EXPIRES_IN)

        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=session_token,
            max_age=int(EXPIRES_IN.total_seconds()),
            httponly=True,
            secure=False,  # Set to True in production with HTTPS
            samesite="lax",
        )

        return {"message": "Profile complete", "redirectUrl": safe_next(payload.next)}
    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/logout")
async def logout(response: Response):
    """Clears session cookie and redirects to login."""
    res = RedirectResponse(url="/login")
    res.delete_cookie(SESSION_COOKIE_NAME)
    return res


# ── PAGES ─────────────────────────────────────────────────────────────────────

def _all_tournaments(tournament_repo, status: str) -> list:
    """Every public tournament with this status (oldest first), in one
    streamed query."""
    return tournament_repo.getTournamentsByStatus(status=status, isExternalPublic=True)


def _by_date_desc(tournaments: list) -> list:
    return sorted(
        tournaments,
        key=lambda t: t.dateTime or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )


@router.get("/")
async def main_page(
    request: Request, 
    user: Optional[dict] = Depends(get_current_user),
    tournament_repo=Depends(get_tournament_repo),
):
    """
    Renders the landing page:
      - `tournaments`: active-status tournaments for the horizontal
        "upcoming" rail. main.html additionally keeps only those whose day
        is today or later, since "active" just means not-yet-archived.
    The past-tournaments showcase below it is static (edited in main.html),
    so archived tournaments aren't loaded here.
    """
    tournaments = _all_tournaments(tournament_repo, "active")

    return templates.TemplateResponse(request, "main.html", {
        "request": request,
        "user": user,
        "tournaments": tournaments,
        "now": datetime.now(timezone.utc),
    })


@router.get("/login")
async def login_page(request: Request, user: Optional[dict] = Depends(get_current_user)):
    if user:
        return RedirectResponse(url=safe_next(request.query_params.get("next")))
    return templates.TemplateResponse(request, "login.html", {"request": request, "user": None})


@router.get("/register")
async def register_page(request: Request, user: Optional[dict] = Depends(get_current_user)):
    return templates.TemplateResponse(request, "register.html", {"request": request, "user": user})


# NOTE: must stay ABOVE /tournaments/{tournament_id}, otherwise "past"
# is captured as a tournament id.
@router.get("/tournaments/past")
async def past_tournaments_page(
    request: Request,
    user: Optional[dict] = Depends(get_current_user),
    tournament_repo=Depends(get_tournament_repo),
):
    """
    Archive of every public archived tournament, grouped into
    series → seasons → days → events (see usecases/tournament_archive.py).
    """
    series = build_series(_all_tournaments(tournament_repo, "archived"))
    return templates.TemplateResponse(request, "past_tournaments.html", {
        "request": request,
        "user": user,
        "series": series,
    })


def _public_page_url(request: Request, tournament_id: str) -> str:
    # Not url_for("tournament_detail_page"): the dashboard router has a
    # handler with the same name, and url_for may resolve to that one.
    return f"{str(request.base_url).rstrip('/')}/tournaments/{tournament_id}"


@router.get("/tournaments/{tournament_id}")
async def tournament_detail_page(
    tournament_id: str,
    request: Request,
    user: Optional[dict] = Depends(get_current_user),
    tournament_repo=Depends(get_tournament_repo),
):
    """Tournament detail view fetched from Firestore."""
    use_case = GetTournamentUseCase(tournament_repo)
    tournament = use_case.execute(tournament_id)

    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    page_url = _public_page_url(request, tournament_id)
    return templates.TemplateResponse(request, "tournament.html", {
        "request": request,
        "user": user,
        "tournament": tournament,
        "admin_club_id": get_admin_club_id(user),
        "view": build_public_view(tournament_id, tournament, page_url),
        "page_url": page_url,
        "og_image": str(request.url_for("static", path="assets/logos/truevar_logo.png")),
    })


@router.get("/tournaments/{tournament_id}/calendar.ics")
async def tournament_calendar(
    tournament_id: str,
    request: Request,
    tournament_repo=Depends(get_tournament_repo),
):
    """Add-to-calendar download for the public tournament page."""
    tournament = GetTournamentUseCase(tournament_repo).execute(tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    page_url = _public_page_url(request, tournament_id)
    ics = build_ics(tournament_id, build_public_view(tournament_id, tournament, page_url), page_url)
    if ics is None:
        raise HTTPException(status_code=404, detail="This tournament has no date yet.")
    return Response(content=ics, media_type="text/calendar; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="tournament-{tournament_id}.ics"',
    })

@router.get("/request-tournament")
async def request_tournament_page(request: Request, user: Optional[dict] = Depends(get_current_user)):
    return templates.TemplateResponse(request, "request_tournament.html", {
        "request": request,
        "turnstile_site_key": turnstile_site_key(),
        "user": user,          # base.html likely reads `user` like your other pages
        "current_user": user,
    })

@router.get("/athletes/new")
async def render_create_athlete_page(
    request: Request,
    user: Optional[dict] = Depends(get_current_user)
):
    admin_club_id = get_admin_club_id(user)
    club_country = ""
    club_sport = ""

    if admin_club_id:
        club_doc = db.collection("clubs").document(admin_club_id).get()
        if club_doc.exists:
            data = club_doc.to_dict()
            club_country = data.get("country", "").upper()
            club_sport = data.get("sport", "").lower()

    return templates.TemplateResponse(request, "create_athlete.html", {
        "request": request,
        "club_country": club_country,
        "club_sport": club_sport,
        "athlete_id": "",
    })


@router.get("/athletes/{athlete_id}/edit")
async def render_edit_athlete_page(
    athlete_id: str,
    request: Request,
    user: Optional[dict] = Depends(get_current_user)
):
    """
    Edit counterpart to render_create_athlete_page. Reuses the exact same
    create_athlete.html template — the template's own JS switches into
    edit mode purely off the non-empty data-athlete-id attribute set here,
    fetches the athlete via GET /api/athletes/{athlete_id}, and PUTs back
    to the same endpoint on save. No server-side prefill logic needed:
    club_country/club_sport are only used here for the (locked, in edit
    mode) sport field's chrome, same as on the create page.
    """
    admin_club_id = get_admin_club_id(user)
    club_country = ""
    club_sport = ""

    if admin_club_id:
        club_doc = db.collection("clubs").document(admin_club_id).get()
        if club_doc.exists:
            data = club_doc.to_dict()
            club_country = data.get("country", "").upper()
            club_sport = data.get("sport", "").lower()

    return templates.TemplateResponse(request, "create_athlete.html", {
        "request": request,
        "club_country": club_country,
        "club_sport": club_sport,
        "athlete_id": athlete_id,
    })