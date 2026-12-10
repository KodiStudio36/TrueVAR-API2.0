import copy
import unicodedata

from fastapi import APIRouter, Depends, HTTPException, Request, status, Query
from pydantic import BaseModel
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Tuple
from firebase_admin import firestore
import os
import secrets

from adapters.database.firebase_case_repository import FirebaseCaseRepository
from infrastructure.tournament_documents import delete_all_files as delete_all_document_files
from infrastructure.routers.inventory_router import remove_tournament_from_inventory, refresh_tournament_in_inventory
from usecases.case_usecase import CreateCaseUseCase
from usecases.tournament_usecase import CreateTournamentUseCase, GetAllTournamentsUseCase, GetTournamentUseCase
from adapters.database.firebase_tournament_repository import FirebaseTournamentRepository

from infrastructure.auth_common import (
    db, JWT_SECRET, JWT_ALGORITHM, SESSION_COOKIE_NAME, EXPIRES_IN,
    create_session_jwt, decode_session_jwt, get_current_user,
    get_admin_club_id, get_user_roles,
)
from infrastructure.routers.operator_auth import require_operator, remove_tournament_from_operators
from infrastructure.pagination import decode_tournament_cursor, encode_tournament_cursor

from adapters.database.firebase_scheduled_broadcast_repository import FirebaseScheduledBroadcastRepository
from adapters.database.firebase_stream_key_repository import FirebaseStreamKeyRepository
from usecases.tournament_usecase import SetTournamentStatusUseCase
from usecases.tournament_usecase import DeleteTournamentUseCase

from domain.ports.tournament_port import TournamentPort

from infrastructure.athlete_roles import (
    ROLE_COACH, ROLE_REFEREE, ROLE_LABELS,
    TOURNAMENT_OFFICIAL_ROLES, CLUB_REGISTRABLE_ROLES,
    sport_data_of, roles_of, has_role, role_details_of, apply_roles,
)

router = APIRouter()

# Dependency Injection for Repository
def get_tournament_repo() -> FirebaseTournamentRepository:
    return FirebaseTournamentRepository(db)

def get_broadcast_repo() -> FirebaseScheduledBroadcastRepository:
    return FirebaseScheduledBroadcastRepository(db)

def get_stream_key_repo() -> FirebaseStreamKeyRepository:
    return FirebaseStreamKeyRepository(db)

# Pydantic Schemas for API Serialization/Validation
class TournamentInfo(BaseModel):
    """Organiser details shown in the public page's info block
    (tournaments/{id}.settings.info). Every field is optional free text;
    infrastructure/public_tournament.py decides how each one is shown."""
    organizer: Optional[str] = None
    venue: Optional[str] = None
    address: Optional[str] = None
    mapUrl: Optional[str] = None
    contactName: Optional[str] = None
    contactEmail: Optional[str] = None
    contactPhone: Optional[str] = None


INFO_MAX_LEN = {"mapUrl": 500}
MAX_ENTRIES_LIMIT = 10000


def _clean_info(info: Optional[TournamentInfo]) -> Dict:
    """Validated settings.info: trimmed, length-capped, empty keys dropped."""
    if info is None:
        return {}
    out: Dict = {}
    for key, value in info.model_dump().items():
        value = (value or "").strip()
        if not value:
            continue
        max_len = INFO_MAX_LEN.get(key, 300)
        if len(value) > max_len:
            raise HTTPException(status_code=400, detail=f"Info field {key} is too long (max {max_len} characters).")
        if key == "mapUrl" and not value.lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="Map link must start with http:// or https://")
        if key == "contactEmail" and ("@" not in value or " " in value):
            raise HTTPException(status_code=400, detail="Contact email doesn't look like an email address.")
        out[key] = value
    return out


def _clean_max_entries(value: Optional[int]) -> Optional[int]:
    """Tournament-wide entry limit; None or 0 means no limit."""
    if not value:
        return None
    if not 1 <= value <= MAX_ENTRIES_LIMIT:
        raise HTTPException(status_code=400, detail=f"Maximum entries must be between 1 and {MAX_ENTRIES_LIMIT}.")
    return value


class CreateTournamentRequest(BaseModel):
    title: str
    location: str
    courtNum: int
    dateTime: datetime
    sport: str
    discipline: str
    provider: str
    mode: str
    isStream: bool
    # New tournaments start hidden from the public site; the tournament
    # page's visibility button (PATCH …/visibility) makes them public.
    isExternalPublic: bool = False
    venueName: str
    numbering: str
    # Registration fields
    isRegistrationOpen: bool = False
    registrationDeadline: Optional[datetime] = None
    categories: Optional[Dict] = None
    categoriesFileName: Optional[str] = None  # shown on the edit page
    # Only meaningful when isRegistrationOpen is False — a pointer to an
    # outside registration site (Google Form, federation portal, etc.)
    # shown on the public tournament page instead of the in-app flow.
    externalRegistrationUrl: Optional[str] = None
    # Public page info block + tournament-wide entry limit (settings.*).
    info: Optional[TournamentInfo] = None
    maxEntries: Optional[int] = None

class UpdateTournamentRequest(BaseModel):
    """Edit page (tournament_create.html in edit mode). Every field is
    optional — only the fields that were sent are written, as a partial
    Firestore update, so splitGroup, status, playlistId, streams etc. are
    never touched. isExternalPublic is NOT here: it has its own endpoint
    (PATCH /tournaments/{id}/visibility)."""
    title: Optional[str] = None
    location: Optional[str] = None
    courtNum: Optional[int] = None
    dateTime: Optional[datetime] = None
    sport: Optional[str] = None
    discipline: Optional[str] = None
    provider: Optional[str] = None
    mode: Optional[str] = None
    isStream: Optional[bool] = None
    venueName: Optional[str] = None
    numbering: Optional[str] = None
    isRegistrationOpen: Optional[bool] = None
    registrationDeadline: Optional[datetime] = None
    externalRegistrationUrl: Optional[str] = None
    info: Optional[TournamentInfo] = None
    maxEntries: Optional[int] = None


class VisibilityUpdate(BaseModel):
    isExternalPublic: bool


class CategoriesUpload(BaseModel):
    categories: Dict
    fileName: Optional[str] = None

class TournamentResponse(BaseModel):
    id: str | None
    title: str
    location: str
    courtNum: int
    dateTime: datetime
    discipline: str
    sport: str
    settings: dict
    playlistId: Optional[str] = None
    streams: Dict[str, Dict[str, str]] = {}

    class Config:
        from_attributes = True

# ── PARA CLASSIFICATION ────────────────────────────────────────────────────
# Fixed set of Para sport-class codes selectable when an athlete is flagged
# isPara=True. Kept as a plain module-level list (not Firestore-driven) since
# this is a small, rarely-changing classification table — mirrors the same
# list rendered in create_athlete.html's paraCategory <select>, and the
# para_class_options match_values in the tournament category schema.
PARA_CATEGORIES = [
    "P11", "P12",
    "P21", "P22", "P23",
    "P31", "P32", "P33", "P34", "P35",
    "P41", "P42", "P43", "P44", "P45",
    "P51", "P52", "P53",
    "P60",
    "P72",
]

# Default para class split used for any para entry type whose schema doesn't
# list its own para_class_options — mirrors DEFAULT_PARA_CLASS_OPTIONS in
# tournament.html, so category codes match on both sides
# (e.g. para_individual_poomsae_seniors_p72_men).
DEFAULT_PARA_CLASS_OPTIONS = [
    {"code": c.lower(), "label": c, "match_value": c} for c in PARA_CATEGORIES
]

class CreateAthleteRequest(BaseModel):
    firstName: str
    lastName: str
    gender: str
    birthday: str  # YYYY-MM-DD from HTML form
    country: str
    sport: str     # "taekwondo" or "boxing"
    rank: int
    associationId: Optional[str] = None  # optional, sport-scoped national/association federation ID
    isPara: bool = False
    paraCategory: Optional[str] = None   # required (one of PARA_CATEGORIES) when isPara is True
    # Extra sport-scoped roles on top of competing (see
    # infrastructure/athlete_roles.py). Clubs can only set "coach" here.
    roles: List[str] = []
    roleDetails: Dict[str, Dict[str, str]] = {}  # {role: {licenseId, level}}


class UpdateAthleteRequest(BaseModel):
    firstName: str
    lastName: str
    gender: str
    birthday: str
    country: str
    rank: int
    associationId: Optional[str] = None
    isPara: bool = False
    paraCategory: Optional[str] = None
    roles: List[str] = []
    roleDetails: Dict[str, Dict[str, str]] = {}

VALID_STATUSES = {"active", "archived"}

class StatusUpdate(BaseModel):
    status: str


@router.post("/tournaments", status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(require_operator("tournament:create"))])
def create_tournament_endpoint(
    payload: CreateTournamentRequest,
    repo: FirebaseTournamentRepository = Depends(get_tournament_repo)
):
    use_case = CreateTournamentUseCase(repo)

    # 1. Create core tournament entity with registration settings
    created_tournament = use_case.execute(
        title=payload.title,
        location=payload.location,
        courtNum=payload.courtNum,
        dateTime=payload.dateTime,
        sport=payload.sport.lower(),
        discipline=payload.discipline.lower(),
        isExternalPublic=payload.isExternalPublic,
        isRegistrationOpen=payload.isRegistrationOpen,
        settings={
            "isStream": payload.isStream,
            "venueName": payload.venueName,
            "numbering": payload.numbering,
            "provider": payload.provider,
            "mode": payload.mode,
            # Consolidated registration config inside settings
            "registrationDeadline": payload.registrationDeadline.isoformat() if payload.registrationDeadline else None,
            # Only stored when registration is closed here — it's a pointer
            # to somewhere else, not something that should coexist with the
            # in-app registration flow.
            "externalRegistrationUrl": (
                (payload.externalRegistrationUrl or "").strip() or None
                if not payload.isRegistrationOpen else None
            ),
            "info": _clean_info(payload.info),
            "maxEntries": _clean_max_entries(payload.maxEntries),
        },
    )

    tournament_id = created_tournament.id

    # 2. Upload category JSON definition to tournament_categories/{tournamentId}
    if payload.isRegistrationOpen and payload.categories:
        db.collection("tournament_categories").document(tournament_id).set({
            "tournamentId": tournament_id,
            "categories": _unwrap_categories(payload.categories),
            "fileName": (payload.categoriesFileName or "").strip() or None,
            "createdAt": firestore.SERVER_TIMESTAMP
        })

    return {"id": tournament_id, "message": "Tournament created successfully"}


@router.get("/tournaments", response_model=List[TournamentResponse])
def dashboard_endpoint(repo=Depends(get_tournament_repo)):
    """Acts as the dashboard aggregator endpoint providing all tournaments."""
    use_case = GetAllTournamentsUseCase(repo)
    return use_case.execute()

@router.get("/tournaments/paginated")
def list_tournaments_paginated(
    status: str = Query("active", pattern="^(active|archived)$"),
    limit: int = Query(10, ge=1, le=50),
    cursor: Optional[str] = Query(None, description="next_cursor from the previous page; omit for the first page"),
    offset: Optional[int] = Query(None, include_in_schema=False),
    isExternalPublic: Optional[bool] = Query(None, description="Filter to publicly-listed tournaments only"),
    repo: TournamentPort = Depends(get_tournament_repo),
):
    """Tournaments by date (oldest first), keyset-paginated: pass the
    previous response's next_cursor until it is null."""
    if offset:
        # Offset paging was removed (Firestore bills every skipped doc). Fail
        # loudly so an old client can't loop forever on page one.
        raise HTTPException(status_code=400, detail="offset is no longer supported; use cursor=<next_cursor>.")
    try:
        pos = decode_tournament_cursor(cursor)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid cursor.")
    tournaments, next_pos = repo.getTournamentsPage(
        status=status, limit=limit, cursor=pos, isExternalPublic=isExternalPublic
    )
    return {
        "tournaments": [
            {
                "id": t.id,
                "title": t.title,
                "location": t.location,
                "courtNum": t.courtNum,
                "dateTime": t.dateTime.isoformat() if t.dateTime else None,
                "discipline": t.discipline,
                "status": t.status,
                "playlistId": getattr(t, "playlistId", None),
                "streams": getattr(t, "streams", {}),
            }
            for t in tournaments
        ],
        "has_more": next_pos is not None,
        "next_cursor": encode_tournament_cursor(next_pos),
    }

@router.get("/tournaments/{tournament_id}/categories")
def get_tournament_categories(tournament_id: str):
    doc = db.collection("tournament_categories").document(tournament_id).get()
    if not doc.exists:
        return {"tournamentId": tournament_id, "categories": {}}

    data = doc.to_dict()
    return {"tournamentId": tournament_id, "categories": data.get("categories", {})}


def _birth_year(athlete_data: dict) -> Optional[int]:
    birthday = athlete_data.get("birthday")
    return birthday.year if hasattr(birthday, "year") else None


def _build_roster_member(athlete_id: str, athlete: dict, sport: Optional[str]) -> dict:
    sport_data = (athlete.get("sports") or {}).get(sport, {}) if sport else {}
    entry = {
        "athleteId": athlete_id,
        "name": athlete.get("displayName") or f"{athlete.get('firstName', '')} {athlete.get('lastName', '')}".strip(),
        "club": sport_data.get("clubName", ""),
        "clubId": sport_data.get("clubId"),
        "country": athlete.get("country"),
    }
    if sport_data.get("rank") is not None:
        entry["rank"] = sport_data["rank"]
    if sport_data.get("associationId"):
        entry["associationId"] = sport_data["associationId"]
    if sport_data.get("isPara"):
        entry["isPara"] = True
        if sport_data.get("paraCategory"):
            entry["paraCategory"] = sport_data["paraCategory"]
    return entry


def get_club_sport(club_id: Optional[str]) -> Optional[str]:
    if not club_id:
        return None
    club_doc = db.collection("clubs").document(club_id).get()
    return club_doc.to_dict().get("sport") if club_doc.exists else None


def _sport_club_fields(a: dict, sport_key: Optional[str]) -> dict:
    """
    Sport-scoped fields surfaced by both athlete search endpoints. isPara /
    paraCategory are included so the registration modal can block non-para
    athletes from para entry types and auto-resolve their para class.
    """
    sport_data = (a.get("sports") or {}).get(sport_key, {}) if sport_key else {}
    return {
        "club": sport_data.get("clubName", ""),
        "clubId": sport_data.get("clubId"),
        "rank": sport_data.get("rank"),
        "isPara": bool(sport_data.get("isPara")),
        "paraCategory": sport_data.get("paraCategory"),
        "roles": roles_of(sport_data),
    }


@router.get("/athletes/search")
def search_athletes(
    q: str = Query(..., min_length=1),
    limit: int = Query(8, ge=1, le=20),
    role: Optional[str] = Query(None, description="Only people holding this role (coach/referee)"),
    user: Optional[dict] = Depends(get_current_user),
):
    admin_club_id = get_admin_club_id(user)
    if not admin_club_id:
        raise HTTPException(status_code=403, detail="Requires an ADMIN role in a club.")
    club_sport = get_club_sport(admin_club_id)
    if not club_sport:
        raise HTTPException(status_code=500, detail="Club has no sport configured.")

    search_key = q.strip().lower()
    if not search_key:
        return {"athletes": []}

    club_field = f"sports.{club_sport}.clubId"

    seen_ids, candidates = set(), []
    for field in ("firstName", "lastName"):
        query = (
            db.collection("athletes")
            .where(club_field, "==", admin_club_id)
            .where(field, ">=", search_key)
            .where(field, "<=", search_key + "\uf8ff")
        )
        for doc in query.stream():
            if doc.id in seen_ids:
                continue
            seen_ids.add(doc.id)
            data = doc.to_dict()
            # Filtered here, not in the query, so docs without a roles
            # field need no index or migration.
            if role and not has_role(sport_data_of(data, club_sport), role):
                continue
            candidates.append({"id": doc.id, **data, "birthYear": _birth_year(data)})

    candidates.sort(key=lambda a: (a.get("lastName", ""), a.get("firstName", "")))

    return {"athletes": [
        {
            "id": a["id"],
            "displayName": a.get("displayName") or f"{a.get('firstName','')} {a.get('lastName','')}".strip(),
            "firstname": a.get("firstName", ""), "lastname": a.get("lastName", ""),
            **_sport_club_fields(a, club_sport),
            "gender": a.get("gender"), "birthYear": a.get("birthYear"),
        }
        for a in candidates[:limit]
    ]}


@router.get("/athletes/search-admin",
            dependencies=[Depends(require_operator("registrations:manage"))])
def search_athletes_admin(
    q: str = Query(..., min_length=1),
    sport: str = Query(..., description="Which sport's club membership to surface"),
    limit: int = Query(8, ge=1, le=20),
    role: Optional[str] = Query(None, description="Only people holding this role (coach/referee)"),
):
    """
    Staff-only athlete search. Backs both the category manager's "+ Add
    Athlete" button AND the live queue's ad hoc match-insert modal
    (see insert_match_endpoint) — same unguarded, all-clubs search.

    TODO: same as admin_move_registration_endpoint — gate behind staff
    auth once it exists.
    """
    search_key = q.strip().lower()
    if not search_key:
        return {"athletes": []}
    sport_key = sport.strip().lower()

    seen_ids, candidates = set(), []
    for field in ("firstName", "lastName"):
        query = db.collection("athletes").where(field, ">=", search_key).where(field, "<=", search_key + "\uf8ff")
        for doc in query.stream():
            if doc.id in seen_ids:
                continue
            seen_ids.add(doc.id)
            data = doc.to_dict()
            if role and not has_role(sport_data_of(data, sport_key), role):
                continue
            candidates.append({"id": doc.id, **data, "birthYear": _birth_year(data)})

    candidates.sort(key=lambda a: (a.get("lastName", ""), a.get("firstName", "")))

    return {"athletes": [
        {
            "id": a["id"],
            "displayName": a.get("displayName") or f"{a.get('firstName','')} {a.get('lastName','')}".strip(),
            **_sport_club_fields(a, sport_key),
            "country": a.get("country"), "gender": a.get("gender"), "birthYear": a.get("birthYear"),
        }
        for a in candidates[:limit]
    ]}


class RegisterEntryRequest(BaseModel):
    athleteIds: List[str]
    entryTypeCode: str
    ageCode: str
    beltClassCode: Optional[str] = None
    paraClassCode: Optional[str] = None
    genderCode: str
    categoryCode: str
    categoryLabel: str


# ── PARA ELIGIBILITY ──────────────────────────────────────────────────────
# An entry_type option in the tournament's category schema can declare:
#   "requires_para": true            → only athletes with isPara may enter
#   "para_class_options": [...]      → each {code, label, match_value}; the
#                                      athlete's paraCategory must equal the
#                                      chosen option's match_value.
# Declaring para_class_options implies requires_para. The frontend resolves
# the class automatically; this is the server-side guarantee for club
# registrations. Staff endpoints (admin-add / admin-move) are exempt.

def _find_entry_type_schema(tournament_id: str, entry_type_code: str) -> Tuple[Optional[dict], List[dict]]:
    """
    (entry_type option, discipline dimensions). A discipline without an
    entry_type dimension has one implicit "individual" type, like
    parseCategories in tournament.html.
    """
    doc = db.collection("tournament_categories").document(tournament_id).get()
    if not doc.exists:
        return None, []
    schemas = ((doc.to_dict() or {}).get("categories") or {}).get("sportSchemas") or {}
    for sport_schema in schemas.values():
        for disc in (sport_schema.get("disciplines") or {}).values():
            dims = disc.get("dimensions") or []
            entry_dim = next((d for d in dims if d.get("key") == "entry_type"), None)
            options = (entry_dim or {}).get("options") or []
            if not options and entry_type_code == "individual":
                return {"code": "individual", "label": "Individual", "participantCount": 1}, dims
            for opt in options:
                if opt.get("code") == entry_type_code:
                    return opt, dims
    return None, []


def _find_entry_type_option(tournament_id: str, entry_type_code: str) -> Optional[dict]:
    return _find_entry_type_schema(tournament_id, entry_type_code)[0]


def _para_rules(opt: Optional[dict], entry_type_code: str) -> Tuple[bool, List[dict]]:
    """
    (requires_para, para_class_options) for an entry type. Mirrors
    parseCategories in tournament.html so the server enforces the same
    rules even when the stored schema predates the para fields:
      - requires_para: false        → explicit opt-out, never para-only
      - requires_para: true, a code starting with "para_", or a non-empty
        para_class_options           → para-only
      - para_class_options present  → that list ([] = para-only, no split)
      - otherwise                   → DEFAULT_PARA_CLASS_OPTIONS (P11…P72)
    """
    opt = opt or {}
    if opt.get("requires_para") is False:
        return False, []
    explicit = opt.get("para_class_options")
    explicit = explicit if isinstance(explicit, list) else None
    requires = (
        opt.get("requires_para") is True
        or (entry_type_code or "").lower().startswith("para_")
        or bool(explicit)
    )
    if not requires:
        return False, []
    return True, (explicit if explicit is not None else DEFAULT_PARA_CLASS_OPTIONS)


def _same_para_class_mode(opt: Optional[dict]) -> Optional[str]:
    """
    same_para_class on an entry type: true / "class" → every member of the
    pair/team must have the exact same paraCategory (P21 + P21); "group" →
    the same family (P21 + P23 → "P2"). Anything else → no check. Mirrors
    sameParaClassMode in tournament.html.
    """
    raw = (opt or {}).get("same_para_class")
    if raw is True or raw == "class":
        return "class"
    if raw == "group":
        return "group"
    return None


def _para_class_key(para_category: Optional[str], mode: str) -> Optional[str]:
    c = str(para_category or "").strip().upper()
    if not c:
        return None
    return c[:2] if mode == "group" else c


def _validate_class_age(
    tournament_id: str,
    entry_type_code: str,
    belt_class_code: Optional[str],
    age_code: str,
) -> None:
    """
    A belt class can declare `age_codes` — the only age divisions it exists
    in (Individual Class A: seniors under 30/40/50 and over 50; Classes
    B–D: under 30 and over 30). Rejects a club registration/edit into an
    age × class combination the schema doesn't offer. Classes without
    age_codes exist in every age division.
    """
    if not belt_class_code:
        return
    opt = _find_entry_type_option(tournament_id, entry_type_code) or {}
    for b in opt.get("belt_class_options") or []:
        if b.get("code") != belt_class_code:
            continue
        allowed = b.get("age_codes")
        if isinstance(allowed, list) and age_code not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"{b.get('label') or belt_class_code} is not offered in this age division.",
            )
        return


# ── ENTRY MEMBERS: AGE / GENDER / BELT / COUNT ────────────────────────────
# Every member of an entry must fit the category on its own. The browser
# used to take age/gender from the first athlete only, and the server
# checked neither, so a pair/team could mix age divisions. Club paths only
# (staff admin-add / admin-move can still place anyone anywhere).

def _dim_options(dims: List[dict], key: str) -> List[dict]:
    return next((d.get("options") or [] for d in dims if d.get("key") == key), [])


def _gender_matches(gender_opt: dict, athlete_gender: Optional[str]) -> bool:
    """Same rules as genderMatches in tournament.html."""
    mv = gender_opt.get("match_value")
    if isinstance(mv, list):
        return athlete_gender in mv
    if mv is None:
        return True
    return mv == athlete_gender


def _validate_entry_members(
    tournament_id: str,
    entry_type_code: str,
    age_code: str,
    belt_class_code: Optional[str],
    para_class_code: Optional[str],
    gender_code: str,
    category_code: str,
    athletes: List[Tuple[str, dict]],
    sport: Optional[str],
) -> None:
    """
    Checks, for a club registration/edit:
      - the member count equals the entry type's participantCount
      - ageCode / beltClassCode / genderCode exist in the schema and the
        categoryCode really is that age / class / para class / gender
      - EVERY member's birth year is inside the age division, gender is
        inside the gender bracket, rank is inside the belt class
    """
    opt, dims = _find_entry_type_schema(tournament_id, entry_type_code)
    if opt is None:
        raise HTTPException(status_code=400, detail="Unknown entry type for this tournament.")
    label = opt.get("label") or entry_type_code

    expected = int(opt.get("participantCount") or 1)
    if len(athletes) != expected:
        raise HTTPException(
            status_code=400,
            detail=f"A {label} entry needs exactly {expected} athlete{'' if expected == 1 else 's'}.",
        )

    age_opt = next((a for a in (opt.get("age_options") or _dim_options(dims, "age"))
                    if a.get("code") == age_code), None)
    if not age_opt:
        raise HTTPException(status_code=400, detail="Unknown age division.")
    gender_opt = next((g for g in (opt.get("gender_options") or _dim_options(dims, "gender"))
                       if g.get("code") == gender_code), None)
    if not gender_opt:
        raise HTTPException(status_code=400, detail="Unknown gender category.")
    belt_opt = None
    if belt_class_code:
        belt_opt = next((b for b in (opt.get("belt_class_options") or [])
                         if b.get("code") == belt_class_code), None)
        if not belt_opt:
            raise HTTPException(status_code=400, detail="Unknown class.")

    # {entryType}_{age}[_{belt}][_{para}]_{gender}[_{weight}] — see
    # category-schema.js. Stops a roster entry landing in the wrong
    # division_rosters doc.
    base = "_".join(p for p in (entry_type_code, age_code, belt_class_code, para_class_code, gender_code) if p)
    if category_code != base and not category_code.startswith(base + "_"):
        raise HTTPException(status_code=400, detail="Category code doesn't match the age division / class / gender.")

    lo, hi = age_opt.get("min"), age_opt.get("max")
    age_label = age_opt.get("label") or age_code
    span = f"{lo if lo is not None else '…'}–{hi if hi is not None else '…'}"
    team_note = " Every member of the entry must be from the same age division." if expected > 1 else ""
    b_lo, b_hi = (belt_opt or {}).get("min"), (belt_opt or {}).get("max")

    for _, a in athletes:
        name = _display_name(a)
        sport_data = (a.get("sports") or {}).get(sport) or {}
        by = _birth_year(a)
        if by is None:
            raise HTTPException(status_code=400, detail=f"{name} has no birthday on their athlete profile.")
        if (lo is not None and by < lo) or (hi is not None and by > hi):
            raise HTTPException(
                status_code=400,
                detail=f"{name} (born {by}) is not in the {age_label} age division ({span}).{team_note}",
            )
        if not _gender_matches(gender_opt, (a.get("gender") or "").lower()):
            raise HTTPException(
                status_code=400,
                detail=f"{name} doesn't fit the {gender_opt.get('label') or gender_code} category.",
            )
        if b_lo is not None or b_hi is not None:
            rank = sport_data.get("rank")
            if rank is None or (b_lo is not None and rank < b_lo) or (b_hi is not None and rank > b_hi):
                raise HTTPException(
                    status_code=400,
                    detail=f"{name}'s rank doesn't fit {belt_opt.get('label') or belt_class_code}."
                           + (" Every member of the entry must be in the same belt class." if expected > 1 else ""),
                )


# ── ONE ENTRY PER ATHLETE PER ENTRY TYPE × AGE DIVISION ───────────────────
# The registration doc id is {categoryCode}_{sorted athleteIds}, so A+B and
# A+C used to be two different docs and both went through. This checks every
# active registration that contains any of the athletes. Applies to club AND
# staff paths — a double entry is never valid.

def _assert_not_registered_twice(
    tx,
    tournament_ref,
    athletes: List[Tuple[str, dict]],
    entry_type_code: str,
    age_code: str,
    ignore_doc_id: Optional[str] = None,
) -> None:
    """
    Read inside the transaction (before any write), so two clubs/tabs
    racing can't both get through. array_contains on a single field needs
    no composite index. ignore_doc_id = the registration being moved.
    """
    regs = tournament_ref.collection("registrations")
    for athlete_id, a in athletes:
        for snap in regs.where("athleteIds", "array_contains", athlete_id).get(transaction=tx):
            if snap.id == ignore_doc_id:
                continue
            r = snap.to_dict() or {}
            if r.get("status", "active") != "active":
                continue
            if r.get("entryTypeCode") == entry_type_code and r.get("ageCode") == age_code:
                raise HTTPException(
                    status_code=409,
                    detail=f"{_display_name(a)} is already registered in "
                           f"{r.get('categoryLabel') or r.get('categoryCode')}. An athlete can be "
                           f"entered only once per entry type and age division.",
                )


def _validate_para_eligibility(
    tournament_id: str,
    entry_type_code: str,
    para_class_code: Optional[str],
    category_code: str,
    athletes: List[Tuple[str, dict]],
    sport: Optional[str],
    require_class: bool = True,
) -> None:
    """
    Para-only entry types accept only athletes with isPara == True (a missing
    isPara field counts as not para). When the entry type splits by para
    class, the class is read from the category code itself
    (…_seniors_p72_men → P72) and every athlete's paraCategory must equal it.

    Called for club registrations/edits only — the staff endpoints
    (admin-add, admin-move) skip it so staff can place anyone anywhere.
    require_class=False tolerates a code without a class segment.
    """
    opt = _find_entry_type_option(tournament_id, entry_type_code)
    requires_para, para_opts = _para_rules(opt, entry_type_code)

    if not requires_para:
        if para_class_code:
            raise HTTPException(status_code=400, detail="This entry type has no para classes.")
        return

    def _name(a: dict) -> str:
        return a.get("displayName") or f"{a.get('firstName', '')} {a.get('lastName', '')}".strip()

    def _sport_data(a: dict) -> dict:
        return (a.get("sports") or {}).get(sport) or {}

    for _, a in athletes:
        if _sport_data(a).get("isPara") is not True:
            raise HTTPException(
                status_code=400,
                detail=f"{_name(a)} is not registered as a para athlete. Only para athletes can enter this category.",
            )

    # Pairs / teams: the category may be mixed (gender, and no class split
    # in the code), but every member must share one para class.
    same_mode = _same_para_class_mode(opt)
    if same_mode and len(athletes) > 1:
        keys = [_para_class_key(_sport_data(a).get("paraCategory"), same_mode) for _, a in athletes]
        missing = [_name(a) for (_, a), k in zip(athletes, keys) if not k]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"{', '.join(missing)} {'has' if len(missing) == 1 else 'have'} no para class set on their athlete profile.",
            )
        if len(set(keys)) > 1:
            got = ", ".join(sorted({str(_sport_data(a).get('paraCategory')).upper() for _, a in athletes}))
            what = "para group" if same_mode == "group" else "para class"
            raise HTTPException(
                status_code=400,
                detail=f"All members must have the same {what} (got {got}).",
            )

    if not para_opts:
        return  # para-only entry type without a class split

    wrapped = f"_{category_code}_"
    in_code = [p for p in para_opts if p.get("code") and f"_{p['code']}_" in wrapped]
    if len(in_code) > 1:
        raise HTTPException(status_code=400, detail="Category code contains more than one para class.")
    chosen = in_code[0] if in_code else None

    if para_class_code and (not chosen or chosen.get("code") != para_class_code):
        raise HTTPException(status_code=400, detail="Category code does not match the para class.")

    if not chosen:
        if require_class:
            raise HTTPException(status_code=400, detail="A para class (e.g. P72) is required for this category.")
        return

    expected = str(chosen.get("match_value") or chosen.get("code") or "").upper()
    for _, a in athletes:
        actual = str(_sport_data(a).get("paraCategory") or "").upper()
        if actual != expected:
            raise HTTPException(
                status_code=400,
                detail=f"{_name(a)} is classified {actual or 'without a para class'}, not {expected}.",
            )


def _execute_registration_create(
    tournament_id: str,
    payload: RegisterEntryRequest,
    requesting_club_id: Optional[str],
    enforce_club_match: bool,
) -> None:
    if not payload.athleteIds:
        raise HTTPException(status_code=400, detail="At least one athlete is required.")
    if len(set(payload.athleteIds)) != len(payload.athleteIds):
        raise HTTPException(status_code=400, detail="The same athlete can't be in one entry twice.")

    tournament_ref = db.collection("tournaments").document(tournament_id)
    tournament_doc = tournament_ref.get()
    tournament_data = tournament_doc.to_dict() if tournament_doc.exists else {}
    sport = tournament_data.get("sport")
    try:
        max_entries = int((tournament_data.get("settings") or {}).get("maxEntries") or 0) or None
    except (TypeError, ValueError):
        max_entries = None

    members = []
    athlete_docs: List[Tuple[str, dict]] = []
    for athlete_id in payload.athleteIds:
        athlete_doc = db.collection("athletes").document(athlete_id).get()
        if not athlete_doc.exists:
            raise HTTPException(status_code=404, detail=f"Athlete {athlete_id} not found.")
        athlete = athlete_doc.to_dict()
        athlete_club_id = ((athlete.get("sports") or {}).get(sport) or {}).get("clubId")
        if enforce_club_match and athlete_club_id != requesting_club_id:
            raise HTTPException(status_code=403, detail="You can only register athletes from your own club.")
        members.append(_build_roster_member(athlete_id, athlete, sport))
        athlete_docs.append((athlete_id, athlete))

    # Eligibility rules bind CLUB registrations only. Staff (admin-add, from
    # the category manager) can put any athlete into any category — e.g. a
    # non-para athlete into a para category, or a class the athlete isn't
    # classified as — so these checks are skipped entirely on that path.
    if enforce_club_match:
        _validate_class_age(tournament_id, payload.entryTypeCode, payload.beltClassCode, payload.ageCode)
        _validate_entry_members(
            tournament_id, payload.entryTypeCode, payload.ageCode, payload.beltClassCode,
            payload.paraClassCode, payload.genderCode, payload.categoryCode, athlete_docs, sport,
        )
        _validate_para_eligibility(
            tournament_id, payload.entryTypeCode, payload.paraClassCode,
            payload.categoryCode, athlete_docs, sport,
        )

    entry_id = "-".join(sorted(payload.athleteIds))

    club_id = requesting_club_id or (members[0].get("clubId") if members else None)
    club_name = members[0].get("club") if members else None
    # Sport-scoped national/association federation ID, same source as the
    # roster member's own "associationId" field (see _build_roster_member)
    # — captured here too so it's on the registration doc itself, not just
    # buried inside division_rosters.
    association_id = members[0].get("associationId") if members else None

    reg_ref = tournament_ref.collection("registrations").document(f"{payload.categoryCode}_{entry_id}")
    roster_ref = tournament_ref.collection("division_rosters").document(payload.ageCode)
    counts_ref = tournament_ref.collection("meta").document("categoryCounts")
    # Denormalized club roll-up, kept in the SAME transaction as the
    # registration write so it never drifts out of sync.
    clubs_ref = tournament_ref.collection("meta").document("registeredClubs")

    transaction = db.transaction()

    @firestore.transactional
    def _register(tx):
        existing = reg_ref.get(transaction=tx)
        if existing.exists and existing.to_dict().get("status", "active") == "active":
            raise HTTPException(status_code=409, detail="This entry is already registered in this category.")
        # One active entry per athlete per entry type × age division
        # (club and staff paths alike).
        _assert_not_registered_twice(tx, tournament_ref, athlete_docs, payload.entryTypeCode, payload.ageCode)

        # Tournament-wide entry limit (settings.maxEntries). Binds clubs
        # only — staff can still add past it from the category manager.
        # Read inside the transaction, so two clubs can't both take the
        # last place.
        if enforce_club_match and max_entries:
            counts = counts_ref.get(transaction=tx).to_dict() or {}
            taken = sum(v for v in counts.values() if isinstance(v, (int, float)))
            if taken >= max_entries:
                raise HTTPException(
                    status_code=409,
                    detail=f"This tournament is full ({max_entries} entries). Contact the organiser to ask about a late place.",
                )

        tx.set(reg_ref, {
            "tournamentId": tournament_id,
            "entryTypeCode": payload.entryTypeCode,
            "ageCode": payload.ageCode,
            "beltClassCode": payload.beltClassCode,
            "paraClassCode": payload.paraClassCode,
            "genderCode": payload.genderCode,
            "categoryCode": payload.categoryCode,
            "categoryLabel": payload.categoryLabel,
            "athleteIds": payload.athleteIds,
            "clubId": club_id,
            "clubName": club_name,
            "associationId": association_id,
            "status": "active",
            "registeredAt": firestore.SERVER_TIMESTAMP,
        })

        tx.set(roster_ref, {
            "athletes": {payload.categoryCode: {entry_id: {"members": members}}}
        }, merge=True)

        tx.set(counts_ref, {payload.categoryCode: firestore.Increment(1)}, merge=True)

        if club_id:
            tx.set(clubs_ref, {
                club_id: {"clubName": club_name, "count": firestore.Increment(1)}
            }, merge=True)

    try:
        _register(transaction)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Registration failed: {exc}")


def _check_registration_window(tournament_id: str, action: str = "register") -> None:
    """
    Enforces isRegistrationOpen + registrationDeadline before a club-facing
    registration is created.

    Called from the club-facing register_entry_endpoint AND
    move_registration_endpoint (editing an entry after the deadline is not
    allowed either). NOT called from remove_registration_endpoint — clubs
    may still withdraw entries after the deadline — and not from the
    admin-* endpoints — staff need to be able to push past
    a deadline (e.g. accepting a late entry by hand).

    registrationDeadline is stored as a plain ISO string inside
    tournaments/{id}.settings (not a Firestore Timestamp), so it's parsed
    defensively here.
    """
    tournament_doc = db.collection("tournaments").document(tournament_id).get()
    if not tournament_doc.exists:
        raise HTTPException(status_code=404, detail="Tournament not found.")

    data = tournament_doc.to_dict()
    if not data.get("isRegistrationOpen"):
        raise HTTPException(
            status_code=403,
            detail="Registration is not open for this tournament." if action == "register"
            else "Registration is closed for this tournament — entries can no longer be changed, only removed.",
        )

    deadline_raw = (data.get("settings") or {}).get("registrationDeadline")
    if not deadline_raw:
        return

    deadline = None
    try:
        if hasattr(deadline_raw, "tzinfo"):  # already a Firestore Timestamp / datetime
            deadline = deadline_raw
        else:
            deadline = datetime.fromisoformat(str(deadline_raw).replace("Z", "+00:00"))
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        deadline = None  # unparseable — fail open rather than blocking every registration on bad data

    if deadline and datetime.now(timezone.utc) > deadline:
        raise HTTPException(
            status_code=403,
            detail=(
                f"The registration deadline for this tournament ({deadline.strftime('%d %b %Y, %H:%M')} UTC) has passed."
                + ("" if action == "register" else " Entries can no longer be changed, only removed.")
            ),
        )


@router.post("/tournaments/{tournament_id}/registrations", status_code=status.HTTP_201_CREATED)
def register_entry_endpoint(
    tournament_id: str,
    payload: RegisterEntryRequest,
    user: Optional[dict] = Depends(get_current_user),
):
    admin_club_id = get_admin_club_id(user)
    if not admin_club_id:
        raise HTTPException(status_code=403, detail="Requires an ADMIN role in a club.")

    _check_registration_window(tournament_id)
    _execute_registration_create(tournament_id, payload, requesting_club_id=admin_club_id, enforce_club_match=True)
    return {"message": "Entry registered", "categoryCode": payload.categoryCode}


@router.post("/tournaments/{tournament_id}/registrations/admin-add", status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(require_operator("registrations:manage"))])
def admin_register_entry_endpoint(tournament_id: str, payload: RegisterEntryRequest):
    _execute_registration_create(tournament_id, payload, requesting_club_id=None, enforce_club_match=False)
    return {"message": "Entry registered", "categoryCode": payload.categoryCode}


@router.get("/athletes/{athlete_id}")
def get_athlete_endpoint(athlete_id: str, user: Optional[dict] = Depends(get_current_user)):
    admin_club_id = get_admin_club_id(user)
    if not admin_club_id:
        raise HTTPException(status_code=403, detail="Requires an ADMIN role in a club.")
    club_sport = get_club_sport(admin_club_id)

    doc = db.collection("athletes").document(athlete_id).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Athlete not found.")

    data = doc.to_dict()
    sport_data = (data.get("sports") or {}).get(club_sport, {})
    if sport_data.get("clubId") != admin_club_id:
        raise HTTPException(status_code=403, detail="You can only view athletes from your own club.")

    birthday = data.get("birthday")

    # firstNameDisplay/lastNameDisplay preserve original casing/diacritics
    # for editing; "firstName"/"lastName" themselves stay lowercased +
    # diacritic-stripped for the prefix-range search queries.
    return {
        "id": athlete_id,
        "displayName": data.get("displayName") or f"{data.get('firstName','')} {data.get('lastName','')}".strip(),
        "firstName": data.get("firstNameDisplay") or data.get("firstName", ""),
        "lastName": data.get("lastNameDisplay") or data.get("lastName", ""),
        "gender": data.get("gender"),
        "birthday": birthday.strftime("%Y-%m-%d") if hasattr(birthday, "strftime") else None,
        "birthYear": _birth_year(data),
        "country": data.get("country"),
        "sport": club_sport,
        "club": sport_data.get("clubName", ""),
        "clubId": sport_data.get("clubId"),
        "associationId": sport_data.get("associationId"),
        "rank": sport_data.get("rank"),
        "isPara": sport_data.get("isPara", False),
        "paraCategory": sport_data.get("paraCategory"),
        "roles": roles_of(sport_data),
        "roleDetails": sport_data.get("roleDetails") or {},
    }


@router.put("/athletes/{athlete_id}")
async def update_athlete_endpoint(
    athlete_id: str,
    payload: UpdateAthleteRequest,
    user: Optional[dict] = Depends(get_current_user),
):
    """
    Edit counterpart to create_athlete_endpoint. Reuses the same club-scoped
    ADMIN check and the same firstName/lastName normalization + display-name
    handling, but resolves the athlete's *existing* sport entry (via the
    admin's own club sport) rather than accepting a sport from the client.
    """
    admin_club_id = get_admin_club_id(user)
    if not admin_club_id:
        raise HTTPException(status_code=403, detail="Requires an ADMIN role in a club.")

    club_sport = get_club_sport(admin_club_id)
    if not club_sport:
        raise HTTPException(status_code=500, detail="Club has no sport configured.")

    athlete_ref = db.collection("athletes").document(athlete_id)
    doc = athlete_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Athlete not found.")

    data = doc.to_dict()
    sport_data = (data.get("sports") or {}).get(club_sport, {})
    if sport_data.get("clubId") != admin_club_id:
        raise HTTPException(status_code=403, detail="You can only edit athletes from your own club.")

    try:
        birth_dt = datetime.strptime(payload.birthday, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid birthday format. Expected YYYY-MM-DD.")

    if payload.isPara and payload.paraCategory not in PARA_CATEGORIES:
        raise HTTPException(status_code=400, detail="A valid para category is required when isPara is set.")

    updated_sport_entry = dict(sport_data)
    updated_sport_entry["rank"] = payload.rank
    updated_sport_entry["isPara"] = payload.isPara
    if payload.isPara and payload.paraCategory:
        updated_sport_entry["paraCategory"] = payload.paraCategory
    else:
        updated_sport_entry.pop("paraCategory", None)

    association_id = (payload.associationId or "").strip()
    if association_id:
        updated_sport_entry["associationId"] = association_id
    else:
        updated_sport_entry.pop("associationId", None)

    # Only "coach" follows the form; referee (granted elsewhere) is kept.
    apply_roles(updated_sport_entry, payload.roles, payload.roleDetails)

    athlete_ref.update({
        "firstName": normalize_name(payload.firstName),
        "lastName": normalize_name(payload.lastName),
        "firstNameDisplay": payload.firstName.strip(),
        "lastNameDisplay": payload.lastName.strip(),
        "displayName": f"{payload.firstName} {payload.lastName}",
        "gender": payload.gender.lower(),
        "birthday": birth_dt,
        "country": payload.country.upper(),
        f"sports.{club_sport}": updated_sport_entry,
    })

    return {"id": athlete_id, "message": "Athlete updated successfully"}


class MoveRegistrationRequest(BaseModel):
    athleteIds: List[str]
    oldCategoryCode: str
    oldAgeCode: str
    newEntryTypeCode: str
    newAgeCode: str
    newBeltClassCode: Optional[str] = None
    newParaClassCode: Optional[str] = None
    newGenderCode: str
    newCategoryCode: str
    newCategoryLabel: str


def _execute_registration_move(
    tournament_id: str,
    payload: MoveRegistrationRequest,
    requesting_club_id: Optional[str],
    enforce_ownership: bool,
) -> None:
    if not payload.athleteIds:
        raise HTTPException(status_code=400, detail="At least one athlete is required.")
    if len(set(payload.athleteIds)) != len(payload.athleteIds):
        raise HTTPException(status_code=400, detail="The same athlete can't be in one entry twice.")

    if payload.oldCategoryCode == payload.newCategoryCode:
        raise HTTPException(status_code=400, detail="New category is the same as the current one.")

    tournament_ref = db.collection("tournaments").document(tournament_id)
    tournament_doc = tournament_ref.get()
    sport = tournament_doc.to_dict().get("sport") if tournament_doc.exists else None

    entry_id = "-".join(sorted(payload.athleteIds))
    old_reg_ref = tournament_ref.collection("registrations").document(f"{payload.oldCategoryCode}_{entry_id}")
    new_reg_ref = tournament_ref.collection("registrations").document(f"{payload.newCategoryCode}_{entry_id}")
    old_roster_ref = tournament_ref.collection("division_rosters").document(payload.oldAgeCode)
    new_roster_ref = tournament_ref.collection("division_rosters").document(payload.newAgeCode)
    counts_ref = tournament_ref.collection("meta").document("categoryCounts")

    transaction = db.transaction()

    @firestore.transactional
    def _move(tx):
        old_reg_snap = old_reg_ref.get(transaction=tx)
        if not old_reg_snap.exists or old_reg_snap.to_dict().get("status", "active") != "active":
            raise HTTPException(status_code=404, detail="Existing registration not found.")
        old_data = old_reg_snap.to_dict()

        if enforce_ownership and old_data.get("clubId") != requesting_club_id:
            raise HTTPException(status_code=403, detail="You can only edit registrations from your own club.")

        new_reg_snap = new_reg_ref.get(transaction=tx)
        if new_reg_snap.exists and new_reg_snap.to_dict().get("status", "active") == "active":
            raise HTTPException(status_code=409, detail="An entry is already registered in the target category.")

        members = []
        athlete_docs: List[Tuple[str, dict]] = []
        for athlete_id in payload.athleteIds:
            athlete_doc = db.collection("athletes").document(athlete_id).get()
            if not athlete_doc.exists:
                raise HTTPException(status_code=404, detail=f"Athlete {athlete_id} not found.")
            athlete = athlete_doc.to_dict()
            members.append(_build_roster_member(athlete_id, athlete, sport))
            athlete_docs.append((athlete_id, athlete))

        # Eligibility rules bind club edits only; staff (admin-move) are
        # unrestricted (see _execute_registration_create).
        if enforce_ownership:
            _validate_class_age(tournament_id, payload.newEntryTypeCode, payload.newBeltClassCode, payload.newAgeCode)
            _validate_entry_members(
                tournament_id, payload.newEntryTypeCode, payload.newAgeCode, payload.newBeltClassCode,
                payload.newParaClassCode, payload.newGenderCode, payload.newCategoryCode, athlete_docs, sport,
            )
            _validate_para_eligibility(
                tournament_id, payload.newEntryTypeCode, payload.newParaClassCode,
                payload.newCategoryCode, athlete_docs, sport,
            )

        # One active entry per athlete per entry type × age division — the
        # entry being moved doesn't count against itself.
        _assert_not_registered_twice(
            tx, tournament_ref, athlete_docs, payload.newEntryTypeCode, payload.newAgeCode,
            ignore_doc_id=old_reg_ref.id,
        )

        tx.set(old_reg_ref, {"status": "moved", "movedTo": new_reg_ref.id}, merge=True)

        # clubName / associationId carry straight over from the existing
        # registration, falling back to the rebuilt members list for older
        # registration docs that predate these fields.
        club_name = old_data.get("clubName") or (members[0].get("club") if members else None)
        association_id = old_data.get("associationId") or (members[0].get("associationId") if members else None)

        tx.set(new_reg_ref, {
            "tournamentId": tournament_id,
            "entryTypeCode": payload.newEntryTypeCode,
            "ageCode": payload.newAgeCode,
            "beltClassCode": payload.newBeltClassCode,
            "paraClassCode": payload.newParaClassCode,
            "genderCode": payload.newGenderCode,
            "categoryCode": payload.newCategoryCode,
            "categoryLabel": payload.newCategoryLabel,
            "athleteIds": payload.athleteIds,
            "clubId": old_data.get("clubId"),
            "clubName": club_name,
            "associationId": association_id,
            "status": "active",
            "registeredAt": firestore.SERVER_TIMESTAMP,
            "movedFrom": old_reg_ref.id,
        })

        tx.update(old_roster_ref, {f"athletes.{payload.oldCategoryCode}.{entry_id}": firestore.DELETE_FIELD})

        tx.set(new_roster_ref, {
            "athletes": {payload.newCategoryCode: {entry_id: {"members": members}}}
        }, merge=True)

        tx.set(counts_ref, {
            payload.oldCategoryCode: firestore.Increment(-1),
            payload.newCategoryCode: firestore.Increment(1),
        }, merge=True)

        # NOTE: no registeredClubs write here on purpose — moving a
        # registration between categories never changes which club owns
        # the entry.

    try:
        _move(transaction)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Move failed: {exc}")


@router.put("/tournaments/{tournament_id}/registrations/move")
def move_registration_endpoint(
    tournament_id: str,
    payload: MoveRegistrationRequest,
    user: Optional[dict] = Depends(get_current_user),
):
    admin_club_id = get_admin_club_id(user)
    if not admin_club_id:
        raise HTTPException(status_code=403, detail="Requires an ADMIN role in a club.")

    _check_registration_window(tournament_id, action="update")
    _execute_registration_move(tournament_id, payload, requesting_club_id=admin_club_id, enforce_ownership=True)
    return {"message": "Registration updated", "categoryCode": payload.newCategoryCode}


@router.put("/tournaments/{tournament_id}/registrations/admin-move",
            dependencies=[Depends(require_operator("registrations:manage"))])
def admin_move_registration_endpoint(tournament_id: str, payload: MoveRegistrationRequest):
    _execute_registration_move(tournament_id, payload, requesting_club_id=None, enforce_ownership=False)
    return {"message": "Registration updated", "categoryCode": payload.newCategoryCode}


def _execute_registration_remove(
    tournament_id: str,
    category_code: str,
    entry_id: str,
    age_code: str,
    requesting_club_id: Optional[str],
    enforce_ownership: bool,
) -> None:
    tournament_ref = db.collection("tournaments").document(tournament_id)
    reg_ref = tournament_ref.collection("registrations").document(f"{category_code}_{entry_id}")
    roster_ref = tournament_ref.collection("division_rosters").document(age_code)
    counts_ref = tournament_ref.collection("meta").document("categoryCounts")
    clubs_ref = tournament_ref.collection("meta").document("registeredClubs")  # keep club roll-up in sync

    transaction = db.transaction()

    @firestore.transactional
    def _remove(tx):
        reg_snap = reg_ref.get(transaction=tx)
        if not reg_snap.exists or reg_snap.to_dict().get("status", "active") != "active":
            raise HTTPException(status_code=404, detail="Registration not found.")

        reg_data = reg_snap.to_dict()
        if enforce_ownership and reg_data.get("clubId") != requesting_club_id:
            raise HTTPException(status_code=403, detail="You can only remove registrations for your own club.")

        tx.set(reg_ref, {"status": "withdrawn"}, merge=True)
        tx.update(roster_ref, {f"athletes.{category_code}.{entry_id}": firestore.DELETE_FIELD})
        tx.set(counts_ref, {category_code: firestore.Increment(-1)}, merge=True)

        club_id = reg_data.get("clubId")
        if club_id:
            tx.set(clubs_ref, {club_id: {"count": firestore.Increment(-1)}}, merge=True)

    try:
        _remove(transaction)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Remove failed: {exc}")


def _check_tournament_not_started(tournament_id: str) -> None:
    """
    Clubs can withdraw entries after the registration deadline, but not once
    the tournament itself has started (tournaments/{id}.dateTime). Staff
    admin-remove is not affected.
    """
    tournament_doc = db.collection("tournaments").document(tournament_id).get()
    if not tournament_doc.exists:
        raise HTTPException(status_code=404, detail="Tournament not found.")

    start_raw = (tournament_doc.to_dict() or {}).get("dateTime")
    if not start_raw:
        return

    start = None
    try:
        if hasattr(start_raw, "tzinfo"):  # Firestore Timestamp / datetime
            start = start_raw
        else:
            start = datetime.fromisoformat(str(start_raw).replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        start = None

    if start and datetime.now(timezone.utc) >= start:
        raise HTTPException(
            status_code=403,
            detail="The tournament has already started — registrations can no longer be removed.",
        )


@router.delete("/tournaments/{tournament_id}/registrations/{category_code}/{entry_id}")
def remove_registration_endpoint(
    tournament_id: str,
    category_code: str,
    entry_id: str,
    age_code: str = Query(..., description="Age division the roster entry lives under"),
    user: Optional[dict] = Depends(get_current_user),
):
    admin_club_id = get_admin_club_id(user)
    if not admin_club_id:
        raise HTTPException(status_code=403, detail="Requires an ADMIN role in a club.")

    _check_tournament_not_started(tournament_id)
    _execute_registration_remove(
        tournament_id, category_code, entry_id, age_code,
        requesting_club_id=admin_club_id, enforce_ownership=True,
    )
    return {"message": "Registration removed"}


@router.delete("/tournaments/{tournament_id}/registrations/admin-remove/{category_code}/{entry_id}",
               dependencies=[Depends(require_operator("registrations:manage"))])
def admin_remove_registration_endpoint(
    tournament_id: str,
    category_code: str,
    entry_id: str,
    age_code: str = Query(..., description="Age division the roster entry lives under"),
):
    """
    Staff-only unguarded remove — the DELETE counterpart to
    admin_register_entry_endpoint / admin_move_registration_endpoint.
    Backs category_manager.html's trash-can button.

    TODO: same as the other admin-* endpoints in this file — gate behind
    real staff auth once it exists.
    """
    _execute_registration_remove(
        tournament_id, category_code, entry_id, age_code,
        requesting_club_id=None, enforce_ownership=False,
    )
    return {"message": "Registration removed"}


@router.get("/tournaments/{tournament_id}/category-counts")
def get_category_counts(tournament_id: str):
    doc = db.collection("tournaments").document(tournament_id).collection("meta").document("categoryCounts").get()
    counts = doc.to_dict() if doc.exists else {}
    total = sum(v for v in counts.values() if isinstance(v, (int, float)))
    return {"tournamentId": tournament_id, "categoryCounts": counts, "totalRegistered": total}


@router.get("/tournaments/{tournament_id}/registered-clubs")
def get_registered_clubs(tournament_id: str):
    """
    Admin-panel-facing read of the denormalized club roll-up: every club
    with at least one active registration in this tournament, and how
    many.
    """
    doc = db.collection("tournaments").document(tournament_id).collection("meta").document("registeredClubs").get()
    data = doc.to_dict() if doc.exists else {}
    clubs = [
        {"clubId": cid, "clubName": info.get("clubName", ""), "count": info.get("count", 0)}
        for cid, info in data.items()
        if info.get("count", 0) > 0
    ]
    clubs.sort(key=lambda c: c["clubName"].lower())
    return {"tournamentId": tournament_id, "clubs": clubs}


# ── POOMSAE DRAW ─────────────────────────────────────────────────────────
# Which poomsae each category performs in round 1, the semi-final and the
# final (two). Settings (named poomsae pools + which pool each age × rank
# group uses) and the draw itself live in ONE doc:
#   tournaments/{id}/meta/poomsaeDraw
#     pools:       [{id, name, poomsae: [key, ...]}]
#     assignments: {"<ageCode>|<beltClassCode>": poolId}
#     excludedRows: {"<entryType>|<ageCode>|<beltClassCode>": true/false}
#     excludedGroups: {"<ageCode>|<beltClassCode>": true/false}  (whole group skipped / drawn;
#                    only where it differs from the page default — classes C/D skipped)
#     draw:        {rows: [{key, label, poolId, round1, semifinal, final: [a, b]}],
#                   generatedAt}
# The random draw happens HERE, not in the browser (secrets.SystemRandom),
# so the result can't be nudged from a devtools console. Every row gets
# four DIFFERENT poomsae — nothing repeats across round 1, semi-final and
# the two finals.
POOMSAE_KEYS = [
    "taeguk_1", "taeguk_2", "taeguk_3", "taeguk_4",
    "taeguk_5", "taeguk_6", "taeguk_7", "taeguk_8",
    "koryo", "keumgang", "taebaek", "pyongwon",
    "sipjin", "jitae", "cheonkwon", "hansu",
]
POOMSAE_NAMES = {
    "taeguk_1": "Taeguk 1. Jang", "taeguk_2": "Taeguk 2. Jang", "taeguk_3": "Taeguk 3. Jang",
    "taeguk_4": "Taeguk 4. Jang", "taeguk_5": "Taeguk 5. Jang", "taeguk_6": "Taeguk 6. Jang",
    "taeguk_7": "Taeguk 7. Jang", "taeguk_8": "Taeguk 8. Jang",
    "koryo": "Koryo", "keumgang": "Keumgang", "taebaek": "Taebaek", "pyongwon": "Pyongwon",
    "sipjin": "Sipjin", "jitae": "Jitae", "cheonkwon": "Cheonkwon", "hansu": "Hansu",
}
POOMSAE_DRAW_SLOTS = 4  # round 1 + semi-final + 2 in the final


class PoomsaePool(BaseModel):
    id: str
    name: str
    poomsae: List[str]


class PoomsaeDrawConfig(BaseModel):
    pools: List[PoomsaePool]
    assignments: Dict[str, str] = {}
    # rowKey -> True (skip) / False (draw), only where the operator changed
    # the page's default (freestyle and para are skipped by default).
    excludedRows: Dict[str, bool] = {}
    # groupKey -> True (skip) / False (draw) for a whole age × rank group,
    # only where it differs from the page default (classes C/D skipped).
    excludedGroups: Dict[str, bool] = {}


class PoomsaeDrawRowRequest(BaseModel):
    key: str                 # "<entryTypeCode>|<ageCode>|<beltClassCode>"
    label: str               # e.g. "Individual Poomsae Cadets Class B"
    poolId: Optional[str] = None
    poomsae: List[str]       # the pool this row draws from


class PoomsaeDrawGenerateRequest(BaseModel):
    rows: List[PoomsaeDrawRowRequest]
    # False = redraw only these rows and keep every other row of the saved draw.
    replaceAll: bool = True


def _poomsae_draw_ref(tournament_id: str):
    return db.collection("tournaments").document(tournament_id).collection("meta").document("poomsaeDraw")


def _clean_poomsae_list(keys: List[str]) -> List[str]:
    """Known keys only, no duplicates, in canonical order."""
    wanted = set(keys or [])
    return [k for k in POOMSAE_KEYS if k in wanted]


# ── Default draw settings ──────────────────────────────────────────────
# Used for any tournament that has no saved draw settings yet (the Save
# settings button stores the tournament's own copy, which then wins).
DEFAULT_POOMSAE_POOLS = [
    {"id": "all_b", "name": "All athletes B",
     "poomsae": ["taeguk_4", "taeguk_5", "taeguk_6", "taeguk_7", "taeguk_8"]},
    {"id": "cadets_a", "name": "Cadets athletes A",
     "poomsae": ["taeguk_4", "taeguk_5", "taeguk_6", "taeguk_7", "taeguk_8", "koryo", "keumgang"]},
    {"id": "juniors_a", "name": "Juniors athletes A",
     "poomsae": ["taeguk_4", "taeguk_5", "taeguk_6", "taeguk_7", "taeguk_8", "koryo", "keumgang", "taebaek"]},
    {"id": "under_40_a", "name": "Under 40 A",
     "poomsae": ["taeguk_6", "taeguk_7", "taeguk_8", "koryo", "keumgang", "taebaek", "pyongwon", "sipjin"]},
    {"id": "under_50_a", "name": "Under 50 A",
     "poomsae": ["taeguk_8", "koryo", "keumgang", "taebaek", "pyongwon", "sipjin", "jitae", "cheonkwon"]},
    {"id": "over_50_a", "name": "Over 50 A",
     "poomsae": ["koryo", "keumgang", "taebaek", "pyongwon", "sipjin", "jitae", "cheonkwon", "hansu"]},
]

# Class A pool by age division; classes B, C, D always use "All athletes B".
DEFAULT_CLASS_A_POOL_BY_AGE = {
    "pupils": "cadets_a",
    "younger_cadets": "cadets_a",
    "cadets": "cadets_a",
    "juniors": "juniors_a",
    "seniors_under_30": "under_40_a",
    "seniors_over_30": "under_40_a",
    "seniors_under_40": "under_40_a",
    "seniors_under_50": "under_50_a",
    "seniors_over_50": "over_50_a",
}
# Groups skipped by default: every Class C and D, plus Class A pupils and
# younger cadets.
DEFAULT_EXCLUDED_CLASS_A_AGES = {"pupils", "younger_cadets"}


def _default_draw_group(age_code: str, belt_code: str) -> Tuple[str, bool]:
    """-> (poolId, excluded) for one "<ageCode>|<beltClassCode>" group."""
    if belt_code == "class_a":
        return (DEFAULT_CLASS_A_POOL_BY_AGE.get(age_code, "under_40_a"),
                age_code in DEFAULT_EXCLUDED_CLASS_A_AGES)
    return "all_b", belt_code in ("class_c", "class_d")


def _draw_groups_of(tournament_id: str) -> List[Tuple[str, str]]:
    """Every (ageCode, beltClassCode) the poomsae schema produces — belt
    classes' `age_codes` respected, like category-schema.js."""
    doc = db.collection("tournament_categories").document(tournament_id).get()
    schemas = ((doc.to_dict() or {}).get("categories") or {}).get("sportSchemas") or {} if doc.exists else {}
    groups: List[Tuple[str, str]] = []
    for sport_schema in schemas.values():
        for key, disc in (sport_schema.get("disciplines") or {}).items():
            if "poomsae" not in str(key).lower():
                continue
            dims = disc.get("dimensions") or []
            age_dim = next((d for d in dims if d.get("key") == "age"), {}) or {}
            entry_dim = next((d for d in dims if d.get("key") == "entry_type"), {}) or {}
            for opt in entry_dim.get("options") or []:
                ages = opt.get("age_options") or age_dim.get("options") or []
                for b in opt.get("belt_class_options") or []:
                    allowed = b.get("age_codes")
                    for a in ages:
                        if isinstance(allowed, list) and a.get("code") not in allowed:
                            continue
                        g = (a.get("code"), b.get("code"))
                        if g not in groups:
                            groups.append(g)
    return groups


def _default_draw_settings(tournament_id: str) -> Dict:
    assignments, excluded = {}, {}
    for age_code, belt_code in _draw_groups_of(tournament_id):
        pool_id, skip = _default_draw_group(age_code, belt_code)
        assignments[f"{age_code}|{belt_code}"] = pool_id
        excluded[f"{age_code}|{belt_code}"] = skip
    return {"pools": copy.deepcopy(DEFAULT_POOMSAE_POOLS), "assignments": assignments, "excludedGroups": excluded}


@router.get("/tournaments/{tournament_id}/poomsae-draw",
            dependencies=[Depends(require_operator("brackets:manage"))])
def get_poomsae_draw(tournament_id: str):
    doc = _poomsae_draw_ref(tournament_id).get()
    data = doc.to_dict() if doc.exists else {}
    defaults = _default_draw_settings(tournament_id)
    has_saved = bool(data.get("pools"))
    return {
        "tournamentId": tournament_id,
        "poomsaeKeys": POOMSAE_KEYS,
        # Nothing saved yet → the default setup above (pools, a pool for
        # every age × rank group, C/D + pupils/younger cadets A skipped).
        "pools": data.get("pools") if has_saved else defaults["pools"],
        "assignments": (data.get("assignments") or {}) if has_saved else defaults["assignments"],
        "excludedRows": data.get("excludedRows") or {},
        "excludedGroups": (data.get("excludedGroups") or {}) if has_saved else defaults["excludedGroups"],
        "defaults": defaults,   # for the page's "Reset to defaults"
        "draw": data.get("draw"),
    }


@router.put("/tournaments/{tournament_id}/poomsae-draw/config",
            dependencies=[Depends(require_operator("brackets:manage"))])
def save_poomsae_draw_config(tournament_id: str, payload: PoomsaeDrawConfig):
    pool_ids = [p.id for p in payload.pools]
    if len(pool_ids) != len(set(pool_ids)):
        raise HTTPException(status_code=400, detail="Two pools share the same id.")
    pools = [{"id": p.id, "name": p.name.strip() or p.id, "poomsae": _clean_poomsae_list(p.poomsae)} for p in payload.pools]
    assignments = {k: v for k, v in (payload.assignments or {}).items() if v in pool_ids}
    excluded_rows = dict(payload.excludedRows or {})
    excluded_groups = {k: bool(v) for k, v in (payload.excludedGroups or {}).items()}
    # merge=<field list> replaces these maps WHOLE (plain merge=True would
    # deep-merge them, so an unticked exclusion could never be removed)
    # while leaving the saved draw untouched.
    _poomsae_draw_ref(tournament_id).set({
        "pools": pools,
        "assignments": assignments,
        "excludedRows": excluded_rows,
        "excludedGroups": excluded_groups,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    }, merge=["pools", "assignments", "excludedRows", "excludedGroups", "updatedAt"])
    return {"ok": True, "pools": pools, "assignments": assignments,
            "excludedRows": excluded_rows, "excludedGroups": excluded_groups}


@router.post("/tournaments/{tournament_id}/poomsae-draw/generate",
             dependencies=[Depends(require_operator("brackets:manage"))])
def generate_poomsae_draw(tournament_id: str, payload: PoomsaeDrawGenerateRequest):
    if not payload.rows:
        raise HTTPException(status_code=400, detail="Nothing to draw.")

    too_small = []
    for row in payload.rows:
        if len(_clean_poomsae_list(row.poomsae)) < POOMSAE_DRAW_SLOTS:
            too_small.append(row.label)
    if too_small:
        raise HTTPException(
            status_code=400,
            detail=f"A draw needs at least {POOMSAE_DRAW_SLOTS} different poomsae in the pool "
                   f"(round 1, semi-final and two in the final). Too few for: {', '.join(too_small[:8])}"
                   + (f" and {len(too_small) - 8} more" if len(too_small) > 8 else ""),
        )

    rng = secrets.SystemRandom()
    drawn = {}
    for row in payload.rows:
        picks = rng.sample(_clean_poomsae_list(row.poomsae), POOMSAE_DRAW_SLOTS)
        drawn[row.key] = {
            "key": row.key,
            "label": row.label,
            "poolId": row.poolId,
            "round1": picks[0],
            "semifinal": picks[1],
            "final": [picks[2], picks[3]],
        }

    ref = _poomsae_draw_ref(tournament_id)
    rows = list(drawn.values())
    if not payload.replaceAll:
        existing = ((ref.get().to_dict() or {}).get("draw") or {}).get("rows") or []
        kept = [r for r in existing if r.get("key") not in drawn]
        # Keep the saved order; redrawn rows stay where they were.
        order = [r.get("key") for r in existing]
        merged = {r["key"]: r for r in kept}
        merged.update(drawn)
        rows = [merged[k] for k in order if k in merged] + [r for k, r in drawn.items() if k not in order]

    draw = {"rows": rows, "generatedAt": datetime.now(timezone.utc).isoformat(), "method": "server-random"}
    ref.set({"draw": draw, "updatedAt": firestore.SERVER_TIMESTAMP}, merge=True)
    return {"ok": True, "draw": draw}


class PoomsaeDrawPickRequest(BaseModel):
    key: str     # draw row key
    slot: str    # "round1" | "semifinal" | "final0" | "final1"
    poomsae: str


# TESTING ONLY — the poomsae draw page's hidden pick mode (Ctrl+Alt+Shift+J)
# sets one slot of an already drawn row by hand. Deliberately leaves no
# trace: the row keeps its shape, and the draw's method / generatedAt are
# untouched. If the chosen poomsae already sits in another slot of the
# row, the two swap, so a row's four poomsae stay all different.
# TOS only — a hand-picked draw must never come from an ordinary operator.
@router.put("/tournaments/{tournament_id}/poomsae-draw/pick",
            dependencies=[Depends(require_operator("tournament:create"))])
def pick_poomsae_draw_slot(tournament_id: str, payload: PoomsaeDrawPickRequest):
    if payload.poomsae not in POOMSAE_NAMES:
        raise HTTPException(status_code=400, detail="Unknown poomsae.")
    if payload.slot not in ("round1", "semifinal", "final0", "final1"):
        raise HTTPException(status_code=400, detail="Unknown slot.")

    ref = _poomsae_draw_ref(tournament_id)
    draw = (ref.get().to_dict() or {}).get("draw") or {}
    row = next((r for r in draw.get("rows") or [] if r.get("key") == payload.key), None)
    if not row:
        raise HTTPException(status_code=404, detail="That category hasn't been drawn yet.")

    final = list(row.get("final") or [None, None]) + [None, None]
    slots = {"round1": row.get("round1"), "semifinal": row.get("semifinal"), "final0": final[0], "final1": final[1]}
    previous = slots[payload.slot]
    for name, value in slots.items():
        if name != payload.slot and value == payload.poomsae:
            slots[name] = previous  # swap instead of repeating a poomsae
    slots[payload.slot] = payload.poomsae

    row["round1"], row["semifinal"] = slots["round1"], slots["semifinal"]
    row["final"] = [slots["final0"], slots["final1"]]
    ref.set({"draw": draw}, merge=True)
    return {"ok": True, "draw": draw}


# ── Drawn poomsae → match docs ─────────────────────────────────────────
# A draw row key is "<entryTypeCode>|<ageCode>|<beltClassCode>"; a category
# code starts with those same codes joined by "_" (category-schema.js:
# {entryType}_{age}[_{belt}][_{para}]_{gender}…). The longest matching
# prefix wins, so "seniors" never steals "seniors_under_30".
# Round → drawn slot: F → the two final poomsae, SF → semi-final, anything
# earlier (PR, QF, R16, RR…) → round 1.
def _draw_rows_of(tournament_id: str) -> List[Dict]:
    doc = _poomsae_draw_ref(tournament_id).get()
    data = doc.to_dict() if doc.exists else {}
    return ((data or {}).get("draw") or {}).get("rows") or []


def _draw_row_for_category(category_code: Optional[str], rows: List[Dict]) -> Optional[Dict]:
    code = str(category_code or "")
    best, best_len = None, -1
    for row in rows:
        parts = [p for p in str(row.get("key") or "").split("|") if p]
        if not parts:
            continue
        prefix = "_".join(parts) + "_"
        if code.startswith(prefix) and len(prefix) > best_len:
            best, best_len = row, len(prefix)
    return best


def _drawn_poomsae_keys(category_code: Optional[str], round_phase: Optional[str], rows: List[Dict]) -> List[str]:
    row = _draw_row_for_category(category_code, rows)
    if not row:
        return []
    if round_phase == "F":
        keys = list(row.get("final") or [])
    elif round_phase == "SF":
        keys = [row.get("semifinal")]
    else:
        keys = [row.get("round1")]
    return [k for k in keys if k in POOMSAE_NAMES]


def _poomsae_field(keys: List[str]) -> List[Dict]:
    return [{"key": k, "name": POOMSAE_NAMES[k]} for k in keys]


@router.post("/tournaments/{tournament_id}/poomsae-draw/apply-to-matches",
             dependencies=[Depends(require_operator("brackets:manage"))])
def apply_poomsae_draw_to_matches(
    tournament_id: str,
    sport: str = Query(...),
    discipline: str = Query(...),
):
    """
    Writes the current draw onto every match already pushed for this
    tournament — for a draw made (or redone) after the brackets were
    pushed. Matches whose category isn't drawn lose any old poomsae.
    """
    rows = _draw_rows_of(tournament_id)
    if not rows:
        raise HTTPException(status_code=400, detail="Nothing drawn yet.")
    matches_query = (
        db.collection("sports").document(sport.lower())
        .collection("disciplines").document(discipline.lower())
        .collection("matches")
        .where("tournamentId", "==", tournament_id)
    )
    updated = cleared = 0
    batch, pending = db.batch(), 0
    for doc in matches_query.stream():
        data = doc.to_dict() or {}
        keys = _drawn_poomsae_keys(data.get("categoryCode"), data.get("roundPhase"), rows)
        if keys:
            batch.update(doc.reference, {"poomsae": _poomsae_field(keys)})
            updated += 1
        elif data.get("poomsae"):
            batch.update(doc.reference, {"poomsae": firestore.DELETE_FIELD})
            cleared += 1
        else:
            continue
        pending += 1
        if pending >= 400:
            batch.commit()
            batch, pending = db.batch(), 0
    if pending:
        batch.commit()
    return {"ok": True, "updated": updated, "cleared": cleared}


@router.delete("/tournaments/{tournament_id}/poomsae-draw/draw",
               dependencies=[Depends(require_operator("brackets:manage"))])
def clear_poomsae_draw(tournament_id: str):
    _poomsae_draw_ref(tournament_id).set({"draw": None, "updatedAt": firestore.SERVER_TIMESTAMP}, merge=True)
    return {"ok": True}


@router.get("/tournaments/{tournament_id}/division-rosters/{age_code}")
def get_division_roster(tournament_id: str, age_code: str):
    doc = (
        db.collection("tournaments").document(tournament_id)
        .collection("division_rosters").document(age_code).get()
    )
    athletes = doc.to_dict().get("athletes", {}) if doc.exists else {}
    _add_birth_months(athletes)
    return {"tournamentId": tournament_id, "ageCode": age_code, "athletes": athletes}


def _birth_month(athlete_data: dict) -> Optional[str]:
    """Birth date as "MM/YY" (printed next to the name on bracket sheets)."""
    birthday = athlete_data.get("birthday")
    return birthday.strftime("%m/%y") if hasattr(birthday, "strftime") else None


def _add_birth_months(athletes: dict) -> None:
    """Stamps "birthMonth" (MM/YY) on every roster member, read from the
    athlete docs — rosters don't store birthdays. One batched read."""
    members = [
        m for entries in athletes.values() if isinstance(entries, dict)
        for entry in entries.values() if isinstance(entry, dict)
        for m in (entry.get("members") or []) if isinstance(m, dict) and m.get("athleteId")
    ]
    ids = list({m["athleteId"] for m in members})
    if not ids:
        return
    months = {}
    for i in range(0, len(ids), 300):
        refs = [db.collection("athletes").document(a) for a in ids[i:i + 300]]
        for snap in db.get_all(refs):
            if snap.exists:
                months[snap.id] = _birth_month(snap.to_dict() or {})
    for m in members:
        if months.get(m["athleteId"]):
            m["birthMonth"] = months[m["athleteId"]]


@router.get("/sports/{sport}/disciplines/{discipline}/pss-hit-level-sets")
def list_pss_hit_level_sets_endpoint(sport: str, discipline: str):
    docs = (
        db.collection("sports").document(sport)
        .collection("disciplines").document(discipline)
        .collection("pssHitLevelSets").stream()
    )
    return {"sport": sport, "discipline": discipline, "sets": [{"id": d.id, **d.to_dict()} for d in docs]}


class BracketCommitBracket(BaseModel):
    categoryCode: str
    categoryLabel: str
    discipline: str
    format: str
    system: str
    orderingStrategy: str
    # Optional — only single_elimination has a real seed-placement
    # strategy. cut_off and round_robin send null.
    placementStrategy: Optional[str] = None
    entries: List[Dict]
    pssHitLevelSetId: Optional[str] = None


class BracketCommitMatch(BaseModel):
    matchId: str
    bracketCategoryCode: str
    round: int
    matchNumber: int
    displayNumber: Optional[float] = None
    blue: Dict
    # Optional — a poomsae cut-off match is a solo, judged performance
    # with no opponent at all.
    red: Optional[Dict] = None
    status: str
    winnerEntryId: Optional[str] = None
    courtId: Optional[str] = None
    queuePosition: Optional[float] = None
    pssSize: Optional[int] = None
    hitLevel: Optional[int] = None
    pssHitLevelSetId: Optional[str] = None
    roundPhase: Optional[str] = None
    roundTime: Optional[str] = None
    breakTime: Optional[str] = None
    isRanked: bool = True  # official/ranked bout vs. friendly/exhibition — see insert_match_endpoint for the ad hoc counterpart
    # Equipment facts the bracket_builder.html scheduler already resolved
    # at generation time.
    resolvedVestGen: Optional[str] = None          # "gen2" | "gen3"
    requiresPlexiHelmet: bool = False               # competition-rule fact for this match's category
    scheduledWithRelaxedConstraints: bool = False    # true if placed via the generator's overflow path
    # POOMSAE only: the poomsae drawn for this match's category and round
    # (Poomsae Draw page) — one key for round 1 / semi-final, two for the
    # final. Stored on the match doc as [{key, name}] in performance order.
    poomsae: Optional[List[str]] = None


# Match fields only some disciplines use (kyorugi). commit_brackets_endpoint
# writes them only when the request includes them.
DISCIPLINE_ONLY_MATCH_FIELDS = (
    "pssSize", "hitLevel", "pssHitLevelSetId", "roundTime", "breakTime",
    "resolvedVestGen", "requiresPlexiHelmet", "scheduledWithRelaxedConstraints",
)


class BracketCommitRequest(BaseModel):
    sport: str
    discipline: str
    brackets: List[BracketCommitBracket]
    matches: List[BracketCommitMatch]
    # Session-local equipment configuration from bracket_builder.html,
    # written to tournaments/{id}/meta/equipment in the SAME commit.
    equipment: Optional[Dict] = None


@router.post("/tournaments/{tournament_id}/brackets/commit", status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(require_operator("brackets:manage"))])
def commit_brackets_endpoint(tournament_id: str, payload: BracketCommitRequest):
    batch = db.batch()
    tournament_ref = db.collection("tournaments").document(tournament_id)
    tournament_doc = tournament_ref.get()
    tournament_name = tournament_doc.to_dict().get("title") if tournament_doc.exists else None

    for b in payload.brackets:
        bracket_ref = tournament_ref.collection("brackets").document()
        bracket_data = b.dict()
        if bracket_data.get("pssHitLevelSetId") is None:
            bracket_data.pop("pssHitLevelSetId", None)  # kyorugi only
        batch.set(bracket_ref, {
            **bracket_data,
            "tournamentId": tournament_id,
            "status": "generated",
            "createdAt": firestore.SERVER_TIMESTAMP,
        })

    matches_ref = (
        db.collection("sports").document(payload.sport)
        .collection("disciplines").document(payload.discipline)
        .collection("matches")
    )


    # Poomsae draw (Poomsae Draw page): the server attaches the drawn
    # poomsae itself, so it never depends on the browser having sent them.
    draw_rows = _draw_rows_of(tournament_id) if "poomsae" in (payload.discipline or "").lower() else []

    real_id_by_local_id = {}
    for m in payload.matches:
        match_number = m.displayNumber if m.displayNumber is not None else m.matchId
        real_id_by_local_id[m.matchId] = f"{tournament_id}_{str(int(match_number)) if isinstance(match_number, float) and match_number.is_integer() else str(match_number)}"

    for m in payload.matches:
        doc_id = real_id_by_local_id[m.matchId]
        match_ref = matches_ref.document(doc_id)

        def _resolve_corner(corner: Optional[Dict]) -> Optional[Dict]:
            if corner is None:
                return None
            corner = dict(corner)
            source = corner.get("source")
            if source and source.get("matchId") in real_id_by_local_id:
                corner["source"] = {**source, "matchId": real_id_by_local_id[source["matchId"]]}
            return corner

        match_doc = {
            "tournamentId": tournament_id,
            "tournamentName": tournament_name,
            "categoryCode": m.bracketCategoryCode,
            "bracketRound": m.round,
            "bracketMatchNumber": m.matchNumber,
            "displayNumber": m.displayNumber,
            "roundPhase": m.roundPhase,
            "blue": _resolve_corner(m.blue),
            "red": _resolve_corner(m.red),
            "status": m.status,
            "winnerEntryId": m.winnerEntryId,
            "courtId": m.courtId,
            "queuePosition": m.queuePosition,
            "isRanked": m.isRanked,
        }
        # Discipline-only fields (kyorugi vests / helmets / round timing /
        # scheduling flags) are written only when the builder actually sent
        # them — the poomsae builder doesn't, so its matches don't get
        # model defaults like requiresPlexiHelmet=false or roundTime.
        sent = getattr(m, "model_fields_set", None) or getattr(m, "__fields_set__", set())
        for field in DISCIPLINE_ONLY_MATCH_FIELDS:
            if field in sent:
                match_doc[field] = getattr(m, field)
        # Builder-sent keys win (it knows single-elimination round depth);
        # otherwise the server works them out from the saved draw.
        poomsae_keys = [k for k in (m.poomsae or []) if k in POOMSAE_NAMES] \
            or _drawn_poomsae_keys(m.bracketCategoryCode, m.roundPhase, draw_rows)
        if poomsae_keys:
            match_doc["poomsae"] = _poomsae_field(poomsae_keys)
        # Omit any field that's genuinely None rather than writing it as
        # an explicit null. Booleans like requiresPlexiHelmet=False are kept.
        match_doc = {k: v for k, v in match_doc.items() if v is not None}
        batch.set(match_ref, match_doc, merge=True)

    if payload.equipment is not None:
        equipment_ref = tournament_ref.collection("meta").document("equipment")
        batch.set(equipment_ref, {
            **payload.equipment,
            "updatedAt": firestore.SERVER_TIMESTAMP,
        })

    batch.commit()
    return {"message": "Brackets committed", "bracketCount": len(payload.brackets), "matchCount": len(payload.matches)}


@router.delete("/tournaments/{tournament_id}/brackets",
               dependencies=[Depends(require_operator("brackets:manage"))])
def clean_brackets_endpoint(
    tournament_id: str,
    sport: str = Query(..., description="Needed to locate this tournament's matches, which live under sports/{sport}/disciplines/{discipline}/matches, not under the tournament doc itself"),
    discipline: str = Query(...),
):
    """
    Wipes everything bracket_builder.html's "Push to Firebase" creates
    for this tournament: every bracket doc, every match doc, and the
    equipment meta doc.

    Deliberately does NOT touch registrations, division_rosters,
    categoryCounts, or registeredClubs.
    """
    tournament_ref = db.collection("tournaments").document(tournament_id)

    def _delete_in_batches(doc_refs: List) -> int:
        deleted = 0
        for i in range(0, len(doc_refs), 400):
            chunk = doc_refs[i:i + 400]
            batch = db.batch()
            for ref in chunk:
                batch.delete(ref)
            batch.commit()
            deleted += len(chunk)
        return deleted

    bracket_refs = [d.reference for d in tournament_ref.collection("brackets").stream()]
    deleted_brackets = _delete_in_batches(bracket_refs)

    matches_query = (
        db.collection("sports").document(sport)
        .collection("disciplines").document(discipline)
        .collection("matches")
        .where("tournamentId", "==", tournament_id)
    )
    match_refs = [d.reference for d in matches_query.stream()]
    deleted_matches = _delete_in_batches(match_refs)

    tournament_ref.collection("meta").document("equipment").delete()

    return {
        "message": "Brackets, matches, and equipment meta cleared.",
        "deletedBrackets": deleted_brackets,
        "deletedMatches": deleted_matches,
    }


# ═══════════════════════════════════════════════════════════════════════════
# LIVE QUEUE / MATCH ADMIN CONSOLE
# ═══════════════════════════════════════════════════════════════════════════
# Backs dashboard/live_queue.html. The match list + realtime updates are
# read directly by the browser via the Firestore web SDK; FastAPI only
# handles admin writes (reorder, status override, ad hoc insert) plus the
# one-time court summary on load. Reordering uses fractional indexing.
# SECURITY: Firestore rules gate reads of `matches`; lock them down before
# exposing the page.
# INDEX: the court query needs a composite index (tournamentId, courtId,
# queuePosition).


@router.get("/firebase-client-config")
def get_firebase_client_config():
    """
    Public (client-safe) Firebase config for the web SDK the live queue
    page uses for realtime onSnapshot listeners.
    """
    return {
        "apiKey": os.getenv("FIREBASE_WEB_API_KEY", ""),
        "authDomain": os.getenv("FIREBASE_AUTH_DOMAIN", ""),
        "projectId": os.getenv("FIREBASE_PROJECT_ID", ""),
        "storageBucket": os.getenv("FIREBASE_STORAGE_BUCKET", ""),
        "messagingSenderId": os.getenv("FIREBASE_MESSAGING_SENDER_ID", ""),
        "appId": os.getenv("FIREBASE_APP_ID", ""),
        "databaseURL": "https://easytkd-default-rtdb.europe-west1.firebasedatabase.app/"
    }


@router.get("/tournaments/{tournament_id}/courts")
def get_tournament_courts(tournament_id: str, repo: TournamentPort = Depends(get_tournament_repo)):
    """
    One-time summary used to build the court tab bar: every courtId in
    use for this tournament, how many matches are pending/ready/done on
    it, and which match is up next.
    """
    tournament = repo.getTournament(tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    matches_ref = (
        db.collection("sports").document(tournament.sport)
        .collection("disciplines").document(tournament.discipline)
        .collection("matches")
        .where("tournamentId", "==", tournament_id)
    )

    courts: Dict[str, Dict] = {}
    for doc in matches_ref.stream():
        m = doc.to_dict()
        court_id = m.get("courtId") or "unassigned"
        c = courts.setdefault(court_id, {
            "courtId": court_id, "total": 0, "pending": 0, "ready": 0, "done": 0, "nextMatch": None,
        })
        c["total"] += 1
        status_val = m.get("status")
        is_done = status_val == "done" or m.get("winnerEntryId") is not None
        if is_done:
            c["done"] += 1
        elif status_val == "ready":
            c["ready"] += 1
        else:
            c["pending"] += 1

        if not is_done and status_val == "ready":
            qp = m.get("queuePosition")
            if qp is not None and (c["nextMatch"] is None or qp < c["nextMatch"]["queuePosition"]):
                c["nextMatch"] = {
                    "matchId": doc.id,
                    "queuePosition": qp,
                    "displayNumber": m.get("displayNumber"),
                    "categoryCode": m.get("categoryCode"),
                }

    return {
        "tournamentId": tournament_id,
        "sport": tournament.sport,
        "discipline": tournament.discipline,
        "courts": sorted(courts.values(), key=lambda c: str(c["courtId"])),
    }


def _fractional_midpoint(prev: Optional[float], nxt: Optional[float], fallback: float = 1.0) -> float:
    """
    Standard fractional/LexoRank-style indexing: the new value sits
    exactly between its two neighbours so nothing else has to move.
    """
    if prev is not None and nxt is not None:
        return (prev + nxt) / 2
    if prev is not None:
        return prev + 1
    if nxt is not None:
        return nxt - 1
    return fallback


class PositionUpdateRequest(BaseModel):
    courtId: str
    prevQueuePosition: Optional[float] = None
    nextQueuePosition: Optional[float] = None
    prevDisplayNumber: Optional[float] = None
    nextDisplayNumber: Optional[float] = None


@router.patch("/matches/{sport}/{discipline}/{match_id}/position",
              dependencies=[Depends(require_operator("matches:manage"))])
def reposition_match_endpoint(sport: str, discipline: str, match_id: str, payload: PositionUpdateRequest):
    """
    Drag-and-drop reorder / re-court. Only writes the one document that
    moved.
    """
    match_ref = (
        db.collection("sports").document(sport)
        .collection("disciplines").document(discipline)
        .collection("matches").document(match_id)
    )
    if not match_ref.get().exists:
        raise HTTPException(status_code=404, detail="Match not found")

    new_queue_position = _fractional_midpoint(payload.prevQueuePosition, payload.nextQueuePosition)
    update = {"courtId": payload.courtId, "queuePosition": new_queue_position}
    if payload.prevDisplayNumber is not None or payload.nextDisplayNumber is not None:
        update["displayNumber"] = _fractional_midpoint(
            payload.prevDisplayNumber, payload.nextDisplayNumber, fallback=new_queue_position
        )
    match_ref.set(update, merge=True)
    return {"message": "Match repositioned", "queuePosition": new_queue_position}


VALID_MATCH_STATUSES = {"pending", "ready", "done", "walkover"}


class MatchStatusUpdateRequest(BaseModel):
    status: str  # "pending" | "ready" | "done" | "walkover"
    winnerEntryId: Optional[str] = None


@router.patch("/matches/{sport}/{discipline}/{match_id}/status",
              dependencies=[Depends(require_operator("matches:manage"))])
def update_match_status_endpoint(sport: str, discipline: str, match_id: str, payload: MatchStatusUpdateRequest):
    """
    Manual status override for the admin console.
    """
    if payload.status not in VALID_MATCH_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {sorted(VALID_MATCH_STATUSES)}")

    match_ref = (
        db.collection("sports").document(sport)
        .collection("disciplines").document(discipline)
        .collection("matches").document(match_id)
    )
    if not match_ref.get().exists:
        raise HTTPException(status_code=404, detail="Match not found")

    update = {"status": payload.status, "assignment": "manual"}
    if payload.winnerEntryId is not None:
        update["winnerEntryId"] = payload.winnerEntryId
    elif payload.status not in ("done", "walkover"):
        # Resetting back to pending/ready clears a stale winner.
        update["winnerEntryId"] = None

    match_ref.set(update, merge=True)
    return {"message": "Status updated", "status": payload.status}


class InsertMatchCorner(BaseModel):
    athleteIds: List[str]
    entryId: Optional[str] = None


class InsertMatchRequest(BaseModel):
    courtId: str
    prevQueuePosition: Optional[float] = None
    nextQueuePosition: Optional[float] = None
    prevDisplayNumber: Optional[float] = None
    nextDisplayNumber: Optional[float] = None
    categoryCode: str
    categoryLabel: str
    blue: InsertMatchCorner
    red: InsertMatchCorner
    isRanked: bool = True
    roundPhase: Optional[str] = "EXH"


@router.post("/tournaments/{tournament_id}/matches/insert", status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(require_operator("matches:manage"))])
def insert_match_endpoint(
    tournament_id: str,
    payload: InsertMatchRequest,
    repo: TournamentPort = Depends(get_tournament_repo),
):
    """
    Creates a brand-new match that slots in between two existing rows in
    the live queue, without renumbering anything else.
    """
    tournament = repo.getTournament(tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    def _resolve_corner(corner: InsertMatchCorner) -> Dict:
        if not corner.athleteIds:
            raise HTTPException(status_code=400, detail="Each corner needs at least one athlete.")
        members = []
        for athlete_id in corner.athleteIds:
            doc = db.collection("athletes").document(athlete_id).get()
            if not doc.exists:
                raise HTTPException(status_code=404, detail=f"Athlete {athlete_id} not found.")
            members.append(doc.to_dict())
        name = " / ".join(
            m.get("displayName") or f"{m.get('firstName','')} {m.get('lastName','')}".strip() for m in members
        )
        first_sport_data = ((members[0].get("sports") or {}).get(tournament.sport) or {}) if members else {}
        return {
            "entryId": corner.entryId or "-".join(sorted(corner.athleteIds)),
            "athleteIds": corner.athleteIds,
            "name": name,
            "country": members[0].get("country") if members else None,
            "clubId": first_sport_data.get("clubId"),
            "clubName": first_sport_data.get("clubName"),
        }

    blue = _resolve_corner(payload.blue)
    red = _resolve_corner(payload.red)

    queue_position = _fractional_midpoint(payload.prevQueuePosition, payload.nextQueuePosition)
    display_number = _fractional_midpoint(
        payload.prevDisplayNumber, payload.nextDisplayNumber, fallback=queue_position
    )

    doc_id = f"{tournament_id}_{display_number}"
    match_ref = (
        db.collection("sports").document(tournament.sport)
        .collection("disciplines").document(tournament.discipline)
        .collection("matches").document(doc_id)
    )

    match_ref.set({
        "tournamentId": tournament_id,
        "tournamentName": tournament.title,
        "categoryCode": payload.categoryCode,
        "categoryLabel": payload.categoryLabel,
        "displayNumber": display_number,
        "roundPhase": payload.roundPhase,
        "blue": blue,
        "red": red,
        "status": "pending",
        "winnerEntryId": None,
        "courtId": payload.courtId,
        "queuePosition": queue_position,
        "isRanked": payload.isRanked,
        "source": "tournament_system_manual_insert",
        "assignment": "manual",
        "createdAt": firestore.SERVER_TIMESTAMP,
    })

    return {
        "message": "Match inserted",
        "matchId": doc_id,
        "queuePosition": queue_position,
        "displayNumber": display_number,
    }


@router.get("/tournaments/{tournament_id}/weighin-data",
            dependencies=[Depends(require_operator("weighin:view"))])
def get_weighin_data(tournament_id: str, repo: TournamentPort = Depends(get_tournament_repo)):
    """
    Single source of truth for the client-generated weigh-in sheet and
    backup registration sheet. Fresh read of active registrations,
    grouped by club. Registrations with no clubId are returned separately
    under "unassigned". Birth year and rank are read straight from each
    athlete doc (birthday, sports.{sport}.rank).
    """
    tournament = repo.getTournament(tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    sport = (tournament.sport or "").lower()

    tournament_ref = db.collection("tournaments").document(tournament_id)
    regs = [
        d.to_dict() for d in tournament_ref.collection("registrations").stream()
        if d.to_dict().get("status", "active") == "active"
    ]

    athlete_ids = {aid for r in regs for aid in r.get("athleteIds", [])}
    athlete_refs = [db.collection("athletes").document(aid) for aid in athlete_ids]
    athletes = {snap.id: snap.to_dict() for snap in db.get_all(athlete_refs) if snap.exists}

    clubs_meta_doc = tournament_ref.collection("meta").document("registeredClubs").get()
    club_names = {cid: info.get("clubName", "") for cid, info in (clubs_meta_doc.to_dict() or {}).items()}

    by_club: Dict[str, Dict] = {}
    for r in regs:
        club_id = r.get("clubId")
        bucket_key = club_id or "__unassigned__"
        club = by_club.setdefault(bucket_key, {
            "clubId": club_id,
            "clubName": club_names.get(club_id, "") if club_id else None,
            "entries": [],
        })
        for athlete_id in r.get("athleteIds", []):
            a = athletes.get(athlete_id, {})
            sport_data = (a.get("sports") or {}).get(sport) or {}
            birthday = a.get("birthday")
            club["entries"].append({
                "athleteId": athlete_id,
                "lastName": a.get("lastNameDisplay") or (a.get("lastName") or "").title(),
                "firstName": a.get("firstNameDisplay") or (a.get("firstName") or "").title(),
                "gender": r.get("genderCode"),
                "categoryLabel": r.get("categoryLabel"),
                "birthYear": _birth_year(a),
                "rank": sport_data.get("rank"),
                # Extra columns for the CSV registration export
                # (category_manager.html → Generate Registration Sheet → CSV).
                "associationId": sport_data.get("associationId") or "",
                "birthday": birthday.date().isoformat() if hasattr(birthday, "date") else (str(birthday)[:10] if birthday else ""),
                "athleteGender": a.get("gender") or "",
                "country": a.get("country") or "",
                "clubName": sport_data.get("clubName") or club["clubName"] or "",
                "categoryCode": r.get("categoryCode") or "",
                "entryTypeCode": r.get("entryTypeCode") or "",
                "isPara": bool(sport_data.get("isPara")),
                "paraCategory": sport_data.get("paraCategory") or "",
                "teammates": [
                    (athletes.get(o) or {}).get("displayName")
                    or f"{(athletes.get(o) or {}).get('firstName', '')} {(athletes.get(o) or {}).get('lastName', '')}".strip()
                    for o in r.get("athleteIds", []) if o != athlete_id
                ],
            })

    for club in by_club.values():
        club["entries"].sort(key=lambda e: (e["lastName"].lower(), e["firstName"].lower()))

    real_clubs = sorted(
        (c for c in by_club.values() if c["clubId"]),
        key=lambda c: (c["clubName"] or "").lower(),
    )
    unassigned = by_club.get("__unassigned__")

    return {
        "tournamentId": tournament_id,
        "tournamentTitle": tournament.title,
        "clubs": real_clubs,
        "unassigned": unassigned,
    }


# ═══════════════════════════════════════════════════════════════════════════
# SPLIT A TOURNAMENT INTO DAYS
# ═══════════════════════════════════════════════════════════════════════════
# Staff pick a day for every category (dashboard: Category Manager → Split
# into Days, templates/dashboard/split_days.html). Day 1 stays THIS
# tournament (same id, " Day 1" added to the title); every other day becomes
# a new tournament — a full copy of this one (settings, category schema,
# coaches/referees, poomsae draw settings) dated one day later per day by
# default — and that day's registrations move into it. Afterwards each day is
# an ordinary, separate tournament (own brackets, matches, results).
#
# What moves for a category assigned to day N (N > 1):
#   tournaments/{id}/registrations/{categoryCode}_{entryId}   (every status)
#   tournaments/{id}/division_rosters/{ageCode}.athletes.{categoryCode}
# Recomputed for every day from its active registrations:
#   meta/categoryCounts, meta/registeredClubs
# Copied to every new day: tournament_categories/{id}, official_registrations,
#   meta/poomsaeDraw (pools, assignments, exclusions, draw).
# Not copied: playlistId / streams (a broadcast belongs to one tournament),
#   brackets, matches, equipment, printedResults.
#
# Refused when brackets or matches already exist (they'd still point at the
# old categories), or when the tournament was already split. Every tournament
# of the split carries splitGroup {groupId, day, days, tournamentIds,
# parentTournamentId}.
#
# Order of writes is "copy first, remove last": the new tournaments and the
# copied registrations exist before anything is deleted from Day 1, so an
# interruption can leave duplicates but never loses a registration.

SPLIT_MAX_DAYS = 7
SPLIT_BATCH = 400


class SplitDay(BaseModel):
    # None → the original start + (day - 1) days. Day 1 keeps the original
    # start unless a date is given.
    dateTime: Optional[datetime] = None


class SplitDaysRequest(BaseModel):
    days: List[SplitDay]                 # index 0 = Day 1 (this tournament)
    assignments: Dict[str, int] = {}     # categoryCode -> day number; missing → Day 1
    dryRun: bool = True
    dayLabel: str = "Day"                # "<title> Day 2"


def _split_title_base(title: str, label: str) -> str:
    """'Slovak Open Day 1' → 'Slovak Open' (so the suffix is never doubled)."""
    t = (title or "").rstrip()
    suffix = f" {label} 1"
    return t[: -len(suffix)] if t.endswith(suffix) else t


def _split_snapshot(tournament_id: str) -> Dict:
    t_ref = db.collection("tournaments").document(tournament_id)
    t_doc = t_ref.get()
    if not t_doc.exists:
        raise HTTPException(status_code=404, detail="Tournament not found.")
    data = t_doc.to_dict() or {}

    regs = {d.id: (d.to_dict() or {}) for d in t_ref.collection("registrations").stream()}
    rosters = {d.id: (d.to_dict() or {}) for d in t_ref.collection("division_rosters").stream()}

    # categoryCode -> summary (active entries only count; withdrawn/moved
    # history still travels with its category)
    categories: Dict[str, Dict] = {}
    for r in regs.values():
        code = r.get("categoryCode")
        if not code:
            continue
        c = categories.setdefault(code, {
            "categoryCode": code,
            "categoryLabel": r.get("categoryLabel") or code,
            "entryTypeCode": r.get("entryTypeCode"),
            "ageCode": r.get("ageCode"),
            "entries": 0,
            "athleteIds": set(),
            "history": 0,
        })
        if r.get("status", "active") == "active":
            c["entries"] += 1
            c["athleteIds"].update(r.get("athleteIds") or [])
        else:
            c["history"] += 1

    blockers: List[str] = []
    if data.get("splitGroup"):
        blockers.append("This tournament was already split into days.")
    if any(True for _ in t_ref.collection("brackets").limit(1).stream()):
        blockers.append("Brackets are already pushed for this tournament — clean them in the bracket builder first, split, then build each day's brackets.")
    sport = (data.get("sport") or "").lower()
    discipline = (data.get("discipline") or "").lower()
    if sport and discipline:
        matches = (
            db.collection("sports").document(sport).collection("disciplines").document(discipline)
            .collection("matches").where("tournamentId", "==", tournament_id).limit(1)
        )
        if any(True for _ in matches.stream()):
            blockers.append("Matches already exist for this tournament.")

    return {"ref": t_ref, "data": data, "regs": regs, "rosters": rosters,
            "categories": categories, "blockers": blockers}


def _iso(v) -> Optional[str]:
    return v.isoformat() if hasattr(v, "isoformat") else (str(v) if v is not None else None)


@router.get("/tournaments/{tournament_id}/split-days",
            dependencies=[Depends(require_operator("tournament:create"))])
def split_days_overview(tournament_id: str):
    """Everything the Split into Days page needs: categories with entries,
    the current title/start and anything that blocks a split."""
    snap = _split_snapshot(tournament_id)
    data = snap["data"]
    cats = sorted(snap["categories"].values(), key=lambda c: c["categoryLabel"])
    return {
        "tournamentId": tournament_id,
        "title": data.get("title"),
        "dateTime": _iso(data.get("dateTime")),
        "sport": data.get("sport"),
        "discipline": data.get("discipline"),
        "splitGroup": data.get("splitGroup"),
        "blockers": snap["blockers"],
        "maxDays": SPLIT_MAX_DAYS,
        "categories": [
            {**{k: v for k, v in c.items() if k != "athleteIds"}, "athleteIds": sorted(c["athleteIds"])}
            for c in cats
        ],
    }


def _commit_in_batches(ops: List[Tuple[str, object, Optional[dict], bool]]) -> None:
    """ops: (kind, ref, data, merge) with kind 'set' | 'update' | 'delete'."""
    for i in range(0, len(ops), SPLIT_BATCH):
        batch = db.batch()
        for kind, ref, payload, merge in ops[i:i + SPLIT_BATCH]:
            if kind == "set":
                batch.set(ref, payload, merge=merge)
            elif kind == "update":
                batch.update(ref, payload)
            else:
                batch.delete(ref)
        batch.commit()


def _counts_and_clubs(regs: List[dict]) -> Tuple[Dict[str, int], Dict[str, dict]]:
    counts: Dict[str, int] = {}
    clubs: Dict[str, dict] = {}
    for r in regs:
        if r.get("status", "active") != "active":
            continue
        code = r.get("categoryCode")
        if code:
            counts[code] = counts.get(code, 0) + 1
        cid = r.get("clubId")
        if cid:
            c = clubs.setdefault(cid, {"clubName": r.get("clubName") or "", "count": 0})
            c["count"] += 1
            if not c["clubName"] and r.get("clubName"):
                c["clubName"] = r.get("clubName")
    return counts, clubs


@router.post("/tournaments/{tournament_id}/split-days",
             dependencies=[Depends(require_operator("tournament:create"))])
def split_days_endpoint(tournament_id: str, payload: SplitDaysRequest):
    n_days = len(payload.days)
    if n_days < 2 or n_days > SPLIT_MAX_DAYS:
        raise HTTPException(status_code=400, detail=f"Choose between 2 and {SPLIT_MAX_DAYS} days.")
    label = (payload.dayLabel or "Day").strip() or "Day"

    snap = _split_snapshot(tournament_id)
    data, regs, rosters, categories = snap["data"], snap["regs"], snap["rosters"], snap["categories"]
    if snap["blockers"]:
        raise HTTPException(status_code=409, detail=" ".join(snap["blockers"]))

    for code, day in payload.assignments.items():
        if not isinstance(day, int) or day < 1 or day > n_days:
            raise HTTPException(status_code=400, detail=f"{code}: day must be between 1 and {n_days}.")
    day_of = {code: payload.assignments.get(code, 1) for code in categories}

    # ── dates and titles ───────────────────────────────────────────────
    start = data.get("dateTime")
    dates: List[Optional[datetime]] = []
    for i, d in enumerate(payload.days):
        if d.dateTime is not None:
            dates.append(d.dateTime)
        elif hasattr(start, "isoformat"):
            dates.append(start + timedelta(days=i))
        else:
            dates.append(None)
    base = _split_title_base(data.get("title") or "", label)
    titles = [f"{base} {label} {i + 1}" for i in range(n_days)]

    # ── plan ───────────────────────────────────────────────────────────
    plan_days = []
    for i in range(n_days):
        day = i + 1
        cats = [c for code, c in categories.items() if day_of[code] == day]
        athletes = set().union(*[c["athleteIds"] for c in cats]) if cats else set()
        plan_days.append({
            "day": day,
            "title": titles[i],
            "dateTime": _iso(dates[i]),
            "categories": len(cats),
            "entries": sum(c["entries"] for c in cats),
            "athletes": len(athletes),
            "categoryCodes": sorted(c["categoryCode"] for c in cats),
        })
    empty_days = [d["day"] for d in plan_days if d["day"] > 1 and d["categories"] == 0]
    if not payload.dryRun and empty_days:
        raise HTTPException(status_code=400, detail=f"Day {', '.join(map(str, empty_days))} has no categories.")

    if payload.dryRun:
        return {"dryRun": True, "days": plan_days}

    # ── 1. new tournaments (Day 2+), copied from this one ──────────────
    t_ref = snap["ref"]
    new_refs = [db.collection("tournaments").document() for _ in range(n_days - 1)]
    all_ids = [tournament_id] + [r.id for r in new_refs]
    group_id = secrets.token_hex(8)
    split_group = lambda day: {
        "groupId": group_id, "day": day, "days": n_days,
        "tournamentIds": all_ids, "parentTournamentId": tournament_id,
    }

    cat_doc = db.collection("tournament_categories").document(tournament_id).get()
    officials = [(d.id, d.to_dict() or {}) for d in t_ref.collection(OFFICIALS).stream()]
    draw_doc = t_ref.collection("meta").document("poomsaeDraw").get()

    ops: List[Tuple[str, object, Optional[dict], bool]] = []
    for i, ref in enumerate(new_refs, start=1):
        doc = copy.deepcopy(data)
        doc.pop("playlistId", None)
        doc.pop("streams", None)
        doc["title"] = titles[i]
        if dates[i] is not None:
            doc["dateTime"] = dates[i]
        doc["splitGroup"] = split_group(i + 1)
        doc["splitAt"] = firestore.SERVER_TIMESTAMP
        ops.append(("set", ref, doc, False))
        if cat_doc.exists:
            ops.append(("set", db.collection("tournament_categories").document(ref.id),
                        {**(cat_doc.to_dict() or {}), "tournamentId": ref.id, "copiedFrom": tournament_id}, False))
        for oid, odata in officials:
            ops.append(("set", ref.collection(OFFICIALS).document(oid), {**odata, "tournamentId": ref.id}, False))
        if draw_doc.exists:
            ops.append(("set", ref.collection("meta").document("poomsaeDraw"), draw_doc.to_dict() or {}, False))
    _commit_in_batches(ops)

    # ── 2. copy registrations + roster entries into their day ──────────
    regs_by_day: Dict[int, List[dict]] = {d: [] for d in range(1, n_days + 1)}
    copy_ops, delete_ops = [], []
    for doc_id, r in regs.items():
        code = r.get("categoryCode")
        day = day_of.get(code, 1)
        if day == 1:
            regs_by_day[1].append(r)
            continue
        target = new_refs[day - 2]
        moved = {**r, "tournamentId": target.id, "splitFrom": tournament_id}
        regs_by_day[day].append(moved)
        copy_ops.append(("set", target.collection("registrations").document(doc_id), moved, False))
        delete_ops.append(("delete", t_ref.collection("registrations").document(doc_id), None, False))

    for age_code, roster in rosters.items():
        athletes = roster.get("athletes") or {}
        per_day: Dict[int, Dict[str, dict]] = {}
        for code, entries in athletes.items():
            day = day_of.get(code, 1)
            if day > 1:
                per_day.setdefault(day, {})[code] = entries
        for day, cat_map in per_day.items():
            target = new_refs[day - 2]
            copy_ops.append(("set", target.collection("division_rosters").document(age_code),
                             {"athletes": cat_map}, True))
            delete_ops.append(("update", t_ref.collection("division_rosters").document(age_code),
                               {f"athletes.{code}": firestore.DELETE_FIELD for code in cat_map}, False))
    _commit_in_batches(copy_ops)

    # ── 3. counts + clubs for every day ────────────────────────────────
    meta_ops = []
    for day in range(1, n_days + 1):
        ref = t_ref if day == 1 else new_refs[day - 2]
        counts, clubs = _counts_and_clubs(regs_by_day[day])
        meta_ops.append(("set", ref.collection("meta").document("categoryCounts"), counts, False))
        meta_ops.append(("set", ref.collection("meta").document("registeredClubs"), clubs, False))
    _commit_in_batches(meta_ops)

    # ── 4. only now remove the moved data from Day 1, then rename it ───
    _commit_in_batches(delete_ops)
    day1 = {"title": titles[0], "splitGroup": split_group(1), "splitAt": firestore.SERVER_TIMESTAMP}
    if payload.days[0].dateTime is not None:
        day1["dateTime"] = payload.days[0].dateTime
    t_ref.set(day1, merge=True)

    for d, tid in zip(plan_days, all_ids):
        d["tournamentId"] = tid
    return {"dryRun": False, "groupId": group_id, "days": plan_days}


# ═══════════════════════════════════════════════════════════════════════════
# FINAL PLACEMENTS / RESULTS COMPUTATION
# ═══════════════════════════════════════════════════════════════════════════

class CategoryResultSummary(BaseModel):
    categoryCode: str
    totalRounds: int
    placementsAssigned: int
    incompleteMatches: int
    status: str  # "complete" | "partial" | "skipped"
    detail: Optional[str] = None


# ── Results computation ────────────────────────────────────────────────
# Every run recomputes EVERY category from its live match docs — nothing
# is skipped because it was computed before, so a replaced / removed
# athlete, a corrected winner or a reopened final always shows up.
#
# Each run writes, per category:
#   tournaments/{id}/results/{categoryCode}   (overwritten every run)
#       {categoryCode, categoryLabel, system, status, computedAt,
#        placements: {entryId: {placement, name, clubId, clubName,
#                               country, onRoster}}}
#       The whole result, including athletes put in by the live queue who
#       have no registration (they're not on the roster). Deleted when the
#       category has no result (yet / any more).
#   division_rosters/{ageCode}.athletes.{cat}.{entryId}.placement
#       The new placement for every roster entry that has one; REMOVED from
#       every roster entry of the category that has none now (a replaced
#       or deleted athlete, a reopened final). The public tournament page
#       reads these.
#
# ALONE IN A CATEGORY: an athlete who is the only entry of a category gets
# placement 1 — shown as 1st on the tournament page — but is flagged
# `alone: true` (on the roster entry, on their results-doc placement and
# on the results doc itself). Club standings count them as "alone", never
# as a 1st (they beat nobody). A lone kyorugi athlete has no bracket and no
# matches at all; a lone poomsae cut-off athlete still performs, and
# gets 1st from the Final as usual (or straight away if they have no match).
# "Only entry" = the bracket doc's entries when there is one (it follows
# replacements / deleted matches), else the registration roster.
#
# The match docs' `resultsProcessed` flag is NOT touched any more — it
# belongs to processMatchResult (its claim against double processing),
# and setting it here marked whole categories "processed" even when
# nothing was computed.
CUT_OFF_PHASE_ORDER = ("F", "SF", "PR")
NOT_PERFORMED_STATUSES = {"withdrawn", "dns", "dsq", "disqualified", "cancelled", "walkover"}
DECIDED_STATUSES = ("done", "walkover", "completed")


def _roster_corner(entry_id: str, entry: Dict) -> Dict:
    """A results-doc corner for a roster entry (no match to take it from)."""
    members = [m for m in (entry.get("members") or []) if isinstance(m, dict)]
    first = members[0] if members else {}
    return {
        "entryId": entry_id,
        "name": " & ".join(m.get("name") or "" for m in members).strip(" &") or entry_id,
        "clubId": first.get("clubId"),
        "clubName": first.get("club"),
        "country": first.get("country"),
    }


def _is_cut_off_category(system: Optional[str], matches: List[Dict], is_poomsae: bool) -> bool:
    if system:
        return system == "cut_off"
    # No bracket doc (e.g. inserted performances): solo poomsae matches only.
    return is_poomsae and bool(matches) and all(
        m.get("format") == "solo" or (m.get("format") != "duel" and not m.get("red"))
        for m in matches
    )


def _is_round_robin_category(system: Optional[str], matches: List[Dict]) -> bool:
    if system:
        return system == "round_robin"
    return bool(matches) and all(str(m.get("roundPhase") or "").startswith("RR") for m in matches)


def _cut_off_score(m: Dict) -> Optional[float]:
    s = (m.get("blue") or {}).get("finalScore")
    if isinstance(s, bool) or not isinstance(s, (int, float)):
        return None
    return s if m.get("status") == "completed" else None


def _num(v) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


# Each helper -> (placements, detail, incomplete)
#   placements  {entryId: (place, corner)} — or None when there's no result yet
#   detail      why there's no result (None otherwise)
#   incomplete  decided-looking matches that couldn't be read

def _elimination_placements(matches: List[Dict]):
    tree = [m for m in matches if m.get("bracketRound") is not None]
    if not tree:
        return None, "No bracketRound data on any match — not a generated bracket.", 0
    total = max(int(m["bracketRound"]) for m in tree)
    final = next((m for m in tree if int(m["bracketRound"]) == total), None)
    if not (final and final.get("status") in DECIDED_STATUSES and final.get("winnerEntryId")):
        return None, "Final has not been decided yet.", 0

    placements: Dict[str, tuple] = {}
    incomplete = 0
    for m in tree:
        r = int(m["bracketRound"])
        winner_id = m.get("winnerEntryId")
        if not (m.get("status") in DECIDED_STATUSES and winner_id):
            incomplete += 1
            continue
        corners = [c for c in (m.get("blue") or {}, m.get("red") or {}) if c.get("entryId")]
        winner = next((c for c in corners if c["entryId"] == winner_id), None)
        if not winner:
            incomplete += 1  # winner isn't one of the corners any more
            continue
        loser = next((c for c in corners if c["entryId"] != winner_id), None)
        if loser:  # none on a walkover against a BYE
            placements[loser["entryId"]] = (2 ** (total - r) + 1, loser)
        if r == total:
            placements[winner_id] = (1, winner)
    return placements, None, incomplete


def _cut_off_placements(matches: List[Dict]):
    """Final athletes by the round's `rank` (processCutOffPerformance), then
    the Semi-Final and Preliminary athletes who didn't go through, the
    numbering continuing. Equal rank (or equal score without rank) = equal
    place. Didn't perform → no place."""
    by_phase: Dict[str, List[Dict]] = {}
    for m in matches:
        by_phase.setdefault(m.get("roundPhase"), []).append(m)
    final = by_phase.get("F") or []
    if not final:
        return None, "No Final round.", 0
    if not all(
        m.get("status") == "completed" or m.get("status") in NOT_PERFORMED_STATUSES or (m.get("blue") or {}).get("empty")
        for m in final
    ):
        return None, "Cut-off Final not finished yet.", 0

    placements: Dict[str, tuple] = {}
    placed = set()
    offset = 0
    for phase in CUT_OFF_PHASE_ORDER:
        group = [
            m for m in by_phase.get(phase, [])
            if (m.get("blue") or {}).get("entryId") and m["blue"]["entryId"] not in placed
        ]

        def _key(m):
            score = _cut_off_score(m)
            rank = m.get("rank")
            return (
                rank if rank is not None else float("inf"),
                -(score if score is not None else -1),
                m.get("matchNumber") or m.get("bracketMatchNumber") or 0,
            )

        group.sort(key=_key)
        prev = None  # (rank, score, place) of the previous placed athlete
        for i, m in enumerate(group):
            corner = m["blue"]
            placed.add(corner["entryId"])
            score = _cut_off_score(m)
            if score is None:
                prev = None
                continue
            rank = m.get("rank")
            same = prev is not None and (rank == prev[0] if rank is not None else score == prev[1])
            place = prev[2] if same else offset + i + 1
            placements[corner["entryId"]] = (place, corner)
            prev = (rank, score, place)
        offset += len(group)
    return placements, None, 0


def _round_robin_placements(matches: List[Dict]):
    """Once every bout is decided: bouts won, then total score, then fewer
    losses (same as roundRobinStandings in live-queue-poomsae-duel.js).
    Equal wins + total = equal place."""
    def over(m):
        return (m.get("status") in DECIDED_STATUSES and m.get("winnerEntryId")) or m.get("status") in NOT_PERFORMED_STATUSES
    if not matches:
        return None, "No bouts.", 0
    if not all(over(m) for m in matches):
        return None, "Not every bout is decided yet.", 0

    table: Dict[str, Dict] = {}
    for m in matches:
        winner_id = m.get("winnerEntryId")
        for side in ("blue", "red"):
            c = m.get(side) or {}
            if not c.get("entryId"):
                continue
            row = table.setdefault(c["entryId"], {"wins": 0, "losses": 0, "total": 0.0, "corner": c})
            row["corner"] = c
            if winner_id == c["entryId"]:
                row["wins"] += 1
            elif winner_id:
                row["losses"] += 1
            row["total"] += _num(c.get("finalScore"))

    rows = sorted(table.items(), key=lambda kv: (-kv[1]["wins"], -kv[1]["total"], kv[1]["losses"]))
    placements: Dict[str, tuple] = {}
    prev = None
    for i, (entry_id, row) in enumerate(rows):
        same = prev is not None and prev[0] == row["wins"] and abs(prev[1] - row["total"]) < 1e-9
        place = prev[2] if same else i + 1
        placements[entry_id] = (place, row["corner"])
        prev = (row["wins"], row["total"], place)
    return placements, None, 0


@router.post("/tournaments/{tournament_id}/results/compute",
             dependencies=[Depends(require_operator("matches:manage"))])
def compute_tournament_results_endpoint(
    tournament_id: str,
    repo: TournamentPort = Depends(get_tournament_repo),
):
    """
    Recomputes every category's placements from its live match docs (see
    the block comment above for what's written where):

      single elimination  loser at bracketRound r → 2 ** (totalRounds - r) + 1,
                          the final's winner → 1. Once the final is decided.
      cut-off (poomsae)   the Final ranking, then the athletes who didn't go
                          through. Once every Final performance is in.
      round robin         bouts won, then total score. Once every bout is
                          decided.
      only one entry      1st, flagged alone (not a 1st in club standings).

    Unranked matches (isRanked false — friendlies, exhibitions) are left
    out entirely. Safe to run any number of times — every run starts from
    scratch.
    """
    tournament = repo.getTournament(tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    tournament_ref = db.collection("tournaments").document(tournament_id)
    is_poomsae = "poomsae" in (tournament.discipline or "").lower()

    # ── read everything once ─────────────────────────────────────────
    by_category: Dict[str, List[Dict]] = {}
    matches_ref = (
        db.collection("sports").document(tournament.sport)
        .collection("disciplines").document(tournament.discipline)
        .collection("matches")
        .where("tournamentId", "==", tournament_id)
    )
    for doc in matches_ref.stream():
        m = doc.to_dict() or {}
        # Unranked (friendly / exhibition, isRanked false) never counts: it
        # gets no placement and doesn't hold up or shift a category's result.
        if m.get("categoryCode") and m.get("isRanked", True) is not False:
            by_category.setdefault(m["categoryCode"], []).append(m)

    bracket_docs: Dict[str, Dict] = {}
    for bdoc in tournament_ref.collection("brackets").stream():
        bd = bdoc.to_dict() or {}
        if bd.get("categoryCode"):
            bracket_docs[bd["categoryCode"]] = bd

    # categoryCode -> [(ageCode, {entryId: entry})] — a category normally
    # lives in one division roster, but don't assume it.
    rosters_by_category: Dict[str, List[tuple]] = {}
    roster_refs: Dict[str, object] = {}
    for rdoc in tournament_ref.collection("division_rosters").stream():
        roster_refs[rdoc.id] = rdoc.reference
        for cat, entries in ((rdoc.to_dict() or {}).get("athletes") or {}).items():
            if isinstance(entries, dict):
                rosters_by_category.setdefault(cat, []).append((rdoc.id, entries))

    existing_results = {d.id for d in tournament_ref.collection("results").stream()}

    # ── compute ──────────────────────────────────────────────────────
    roster_updates: Dict[str, Dict[str, object]] = {}   # ageCode -> {fieldPath: value}
    result_writes: List[tuple] = []                      # ("set", code, data) | ("delete", code, None)
    results: List[CategoryResultSummary] = []

    # + categories with a stored result but no ranked matches any more (all
    # unranked / deleted): their result and placements get cleared.
    # + categories with exactly one entry and nothing pushed (a lone kyorugi
    # athlete never gets a bracket): they get 1st, flagged alone.
    def _roster_entries(cat: str) -> Dict[str, Dict]:
        out: Dict[str, Dict] = {}
        for _age, entries in rosters_by_category.get(cat, []):
            out.update({eid: e for eid, e in entries.items() if isinstance(e, dict)})
        return out

    single_roster = {cat for cat in rosters_by_category if len(_roster_entries(cat)) == 1}
    categories = sorted(set(by_category) | set(bracket_docs) | existing_results | single_roster)
    for cat in categories:
        matches = by_category.get(cat, [])
        bdoc = bracket_docs.get(cat) or {}
        system_field = bdoc.get("system")

        # Who is in the category now: the bracket's entries, else the roster.
        roster_entries = _roster_entries(cat)
        bracket_entries = bdoc.get("entries")
        if isinstance(bracket_entries, list) and bracket_entries:
            people = [e.get("entryId") for e in bracket_entries if isinstance(e, dict) and e.get("entryId")]
        else:
            people = list(roster_entries)
        alone_id = people[0] if len(people) == 1 else None

        if _is_cut_off_category(system_field, matches, is_poomsae):
            system = "cut_off"
            placements, detail, incomplete = _cut_off_placements(matches)
            rounds = len({m.get("roundPhase") for m in matches if m.get("roundPhase")})
        elif _is_round_robin_category(system_field, matches):
            system = "round_robin"
            placements, detail, incomplete = _round_robin_placements(matches)
            rounds = len({m.get("roundPhase") for m in matches if m.get("roundPhase")})
        else:
            system = "single_elimination"
            placements, detail, incomplete = _elimination_placements(matches)
            rounds = max([int(m["bracketRound"]) for m in matches if m.get("bracketRound") is not None] or [0])

        if alone_id and not matches:
            # Only entry, nothing to fight / perform: 1st, flagged alone.
            entry = roster_entries.get(alone_id)
            bentry = next((e for e in (bracket_entries or []) if isinstance(e, dict) and e.get("entryId") == alone_id), None)
            corner = _roster_corner(alone_id, entry) if entry else {
                "entryId": alone_id, "name": (bentry or {}).get("name"), "clubId": (bentry or {}).get("clubId"),
                "clubName": (bentry or {}).get("clubName"), "country": (bentry or {}).get("country"),
            }
            placements, detail, incomplete = {alone_id: (1, corner)}, None, 0
        # Alone = the only entry AND the only one placed (a lone cut-off
        # athlete who performed). Never when others were placed too.
        is_alone = bool(alone_id and placements and set(placements) == {alone_id})

        new = placements or {}
        on_roster = set()
        removed = 0
        for age_code, entries in rosters_by_category.get(cat, []):
            for entry_id, entry in entries.items():
                if not isinstance(entry, dict):
                    continue
                path = f"athletes.{cat}.{entry_id}.placement"
                had = entry.get("placement")
                alone_path = f"athletes.{cat}.{entry_id}.alone"
                if entry_id in new:
                    on_roster.add(entry_id)
                    if had != new[entry_id][0]:
                        roster_updates.setdefault(age_code, {})[path] = new[entry_id][0]
                elif had is not None:
                    roster_updates.setdefault(age_code, {})[path] = firestore.DELETE_FIELD
                    removed += 1
                # 1st on the page, but not counted as a win in club standings.
                if is_alone and entry_id in new:
                    if entry.get("alone") is not True:
                        roster_updates.setdefault(age_code, {})[alone_path] = True
                elif "alone" in entry:
                    roster_updates.setdefault(age_code, {})[alone_path] = firestore.DELETE_FIELD

        if placements is None:
            if cat in existing_results:
                result_writes.append(("delete", cat, None))
            note = detail + (f" {removed} old placement(s) removed." if removed else "")
            results.append(CategoryResultSummary(
                categoryCode=cat, totalRounds=rounds, placementsAssigned=0,
                incompleteMatches=incomplete, status="skipped", detail=note,
            ))
            continue

        result_writes.append(("set", cat, {
            "categoryCode": cat,
            "categoryLabel": bdoc.get("categoryLabel") or cat,
            "system": system,
            "status": "partial" if incomplete else "complete",
            "computedAt": firestore.SERVER_TIMESTAMP,
            # Only entry of the category — club standings count it as
            # "alone", not as a 1st place.
            "alone": is_alone,
            "placements": {
                entry_id: {
                    "placement": place,
                    "name": corner.get("name"),
                    "clubId": corner.get("clubId"),
                    "clubName": corner.get("clubName"),
                    "country": corner.get("country"),
                    "onRoster": entry_id in on_roster,
                    **({"alone": True} if is_alone else {}),
                }
                for entry_id, (place, corner) in new.items()
            },
        }))

        notes = []
        if is_alone:
            notes.append("Only entry — 1st place, counted as \"alone\" (not a 1st) in club standings.")
        if not new:
            notes.append("No placements could be derived from the matches.")
        off_roster = [corner.get("name") or eid for eid, (_, corner) in new.items() if eid not in on_roster]
        if off_roster:
            notes.append(f"Not on the registration roster (results only): {', '.join(off_roster)}.")
        if removed:
            notes.append(f"{removed} old placement(s) removed.")
        if incomplete:
            notes.append(f"{incomplete} match(es) couldn't be read.")
        results.append(CategoryResultSummary(
            categoryCode=cat, totalRounds=rounds, placementsAssigned=len(new),
            incompleteMatches=incomplete,
            status="complete" if new and not incomplete else "partial",
            detail=" ".join(notes) or None,
        ))

    # ── write ────────────────────────────────────────────────────────
    ops = []
    for age_code, fields in roster_updates.items():
        if fields:
            ops.append(("update", roster_refs[age_code], fields))
    results_col = tournament_ref.collection("results")
    for kind, cat, data in result_writes:
        ops.append((kind, results_col.document(cat), data))
    for i in range(0, len(ops), 400):
        batch = db.batch()
        for kind, ref, data in ops[i:i + 400]:
            if kind == "update":
                batch.update(ref, data)
            elif kind == "set":
                batch.set(ref, data)
            else:
                batch.delete(ref)
        batch.commit()

    return {
        "tournamentId": tournament_id,
        "categoriesProcessed": len([r for r in results if r.status != "skipped"]),
        "categoriesSkipped": len([r for r in results if r.status == "skipped"]),
        "results": [r.dict() for r in results],
    }


@router.get("/tournaments/{tournament_id}", response_model=TournamentResponse)
def tournament_page_endpoint(tournament_id: str, repo=Depends(get_tournament_repo)):
    """Acts as the dedicated view state for a single tournament profile."""
    use_case = GetTournamentUseCase(repo)
    tournament = use_case.execute(tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    return tournament


class CreateCaseRequest(BaseModel):
    name: str

def get_case_repo() -> FirebaseCaseRepository:
    return FirebaseCaseRepository(db)

@router.post("/cases", status_code=status.HTTP_201_CREATED)
def create_case_endpoint(payload: CreateCaseRequest, repo=Depends(get_case_repo)):
    """API endpoint for the Javascript prompt to send data to."""
    use_case = CreateCaseUseCase(repo)
    use_case.execute(name=payload.name)
    return {"message": "Case created successfully"}

# ═══════════════════════════════════════════════════════════════════════════
# EDITING A TOURNAMENT
# ═══════════════════════════════════════════════════════════════════════════
# Edit page: /dashboard/tournaments/{id}/edit (tournament_create.html in edit
# mode). Every write is a partial Firestore update() of only the fields that
# were sent — the old version rebuilt the whole document through
# UpdateTournamentUseCase and lost fields the model doesn't carry
# (isRegistrationOpen, splitGroup, playlistId, streams, …).
#
#   PATCH  /tournaments/{id}             title, date, courts, sport, settings,
#   PUT    /tournaments/{id}             registration (same handler — PUT kept
#                                        for anything still calling it)
#   PATCH  /tournaments/{id}/visibility  {"isExternalPublic": bool}
#   PUT    /tournaments/{id}/categories  {"categories": {...}, "fileName"}
#   DELETE /tournaments/{id}/categories  removes tournament_categories/{id}

MAX_TITLE_LEN = 200
MAX_TEXT_LEN = 200


def _existing_tournament(tournament_id: str):
    """(ref, data) of a tournament, 404 if it doesn't exist."""
    ref = db.collection("tournaments").document(tournament_id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Tournament not found")
    return ref, snap.to_dict() or {}


def _as_utc(dt: datetime) -> datetime:
    """Naive = UTC (the forms send raw UTC digits)."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _clean_text(value: Optional[str], label: str, required: bool = False, max_len: int = MAX_TEXT_LEN) -> Optional[str]:
    value = (value or "").strip()
    if required and not value:
        raise HTTPException(status_code=400, detail=f"{label} can't be empty.")
    if len(value) > max_len:
        raise HTTPException(status_code=400, detail=f"{label} is too long (max {max_len} characters).")
    return value or None


def _unwrap_categories(categories: Dict) -> Dict:
    """Accepts the file as {"sportSchemas": …} or {"categories": {"sportSchemas": …}}."""
    if isinstance(categories.get("categories"), dict):
        return categories["categories"]
    return categories


@router.patch("/tournaments/{tournament_id}", status_code=200,
              dependencies=[Depends(require_operator("tournament:edit"))])
@router.put("/tournaments/{tournament_id}", status_code=200,
            dependencies=[Depends(require_operator("tournament:edit"))])
def update_tournament_endpoint(tournament_id: str, payload: UpdateTournamentRequest):
    ref, current = _existing_tournament(tournament_id)
    sent = getattr(payload, "model_fields_set", None) or getattr(payload, "__fields_set__", set())
    upd: Dict = {}

    if "title" in sent:
        upd["title"] = _clean_text(payload.title, "Title", required=True, max_len=MAX_TITLE_LEN)
    if "location" in sent:
        upd["location"] = _clean_text(payload.location, "Location", required=True)
    if "courtNum" in sent:
        if payload.courtNum is None or not 1 <= payload.courtNum <= 50:
            raise HTTPException(status_code=400, detail="Number of courts must be between 1 and 50.")
        upd["courtNum"] = payload.courtNum
    if "dateTime" in sent:
        if payload.dateTime is None:
            raise HTTPException(status_code=400, detail="Date and time are required.")
        upd["dateTime"] = _as_utc(payload.dateTime)
    if "sport" in sent:
        upd["sport"] = _clean_text(payload.sport, "Sport", required=True).lower()
    if "discipline" in sent:
        upd["discipline"] = _clean_text(payload.discipline, "Discipline", required=True).lower()

    # settings.* as dotted paths — the other settings keys stay as they are.
    for key in ("provider", "mode", "venueName", "numbering"):
        if key in sent:
            upd[f"settings.{key}"] = _clean_text(getattr(payload, key), key)
    if "isStream" in sent:
        upd["settings.isStream"] = bool(payload.isStream)
    if "info" in sent:
        upd["settings.info"] = _clean_info(payload.info)  # whole block replaced
    if "maxEntries" in sent:
        upd["settings.maxEntries"] = _clean_max_entries(payload.maxEntries)

    # Registration: in-app (deadline) OR an external link — never both, same
    # rule as create_tournament_endpoint.
    reg_open = bool(payload.isRegistrationOpen) if "isRegistrationOpen" in sent \
        else bool(current.get("isRegistrationOpen"))
    if "isRegistrationOpen" in sent:
        upd["isRegistrationOpen"] = reg_open
    if not reg_open and ("isRegistrationOpen" in sent or "registrationDeadline" in sent):
        upd["settings.registrationDeadline"] = None
    elif reg_open and "registrationDeadline" in sent:
        upd["settings.registrationDeadline"] = (
            _as_utc(payload.registrationDeadline).isoformat() if payload.registrationDeadline else None
        )
    if "externalRegistrationUrl" in sent or "isRegistrationOpen" in sent:
        url = (_clean_text(payload.externalRegistrationUrl, "External registration link", max_len=500)
               if "externalRegistrationUrl" in sent
               else (current.get("settings") or {}).get("externalRegistrationUrl"))
        if url and not url.lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="External registration link must start with http:// or https://")
        upd["settings.externalRegistrationUrl"] = None if reg_open else (url or None)

    if not upd:
        return {"message": "Nothing to update.", "updated": []}

    upd["updatedAt"] = firestore.SERVER_TIMESTAMP
    ref.update(upd)

    # Equipment scheduled for this tournament keeps a copy of its title/date.
    if "title" in upd or "dateTime" in upd:
        try:
            refresh_tournament_in_inventory(tournament_id, {**current, **upd})
        except Exception:
            pass  # a stale copy is cosmetic; never fail the save over it

    return {"message": "Tournament updated.", "updated": sorted(k for k in upd if k != "updatedAt")}


@router.patch("/tournaments/{tournament_id}/visibility",
              dependencies=[Depends(require_operator("tournament:edit"))])
def set_tournament_visibility(tournament_id: str, payload: VisibilityUpdate):
    """isExternalPublic lives at the top level of the tournament doc (the
    public list filters on it). An old copy inside settings is removed so
    the two can't disagree."""
    ref, current = _existing_tournament(tournament_id)
    upd: Dict = {"isExternalPublic": payload.isExternalPublic, "updatedAt": firestore.SERVER_TIMESTAMP}
    if "isExternalPublic" in (current.get("settings") or {}):
        upd["settings.isExternalPublic"] = firestore.DELETE_FIELD
    ref.update(upd)
    return {"id": tournament_id, "isExternalPublic": payload.isExternalPublic}


@router.put("/tournaments/{tournament_id}/categories",
            dependencies=[Depends(require_operator("tournament:edit"))])
def upload_tournament_categories(tournament_id: str, payload: CategoriesUpload):
    """Replaces tournament_categories/{id}.categories with the uploaded file.
    update() on the "categories" key replaces the whole map — set(merge=True)
    would merge the new schema into the old one key by key."""
    _existing_tournament(tournament_id)
    categories = _unwrap_categories(payload.categories)
    if not isinstance(categories.get("sportSchemas"), dict) or not categories["sportSchemas"]:
        raise HTTPException(status_code=400, detail='This isn\'t a categories file — it has no "sportSchemas".')

    cat_ref = db.collection("tournament_categories").document(tournament_id)
    fields = {
        "categories": categories,
        "fileName": _clean_text(payload.fileName, "File name"),
        "updatedAt": firestore.SERVER_TIMESTAMP,
    }
    if cat_ref.get().exists:
        cat_ref.update(fields)
    else:
        cat_ref.set({"tournamentId": tournament_id, "createdAt": firestore.SERVER_TIMESTAMP, **fields})
    return {"message": "Categories uploaded.", "sports": sorted(categories["sportSchemas"].keys())}


@router.delete("/tournaments/{tournament_id}/categories",
               dependencies=[Depends(require_operator("tournament:edit"))])
def delete_tournament_categories(tournament_id: str):
    """Deletes tournament_categories/{id} with any subcollections.
    Registrations already made are kept."""
    _existing_tournament(tournament_id)
    cat_ref = db.collection("tournament_categories").document(tournament_id)
    if not cat_ref.get().exists:
        return {"message": "This tournament has no categories file."}
    _delete_doc_tree(cat_ref)
    return {"message": "Categories file removed."}


@router.patch("/tournaments/{tournament_id}/status",
              dependencies=[Depends(require_operator("tournament:archive"))])
def update_tournament_status(
    tournament_id: str,
    payload: StatusUpdate,
    repo: TournamentPort = Depends(get_tournament_repo),
    broadcast_repo=Depends(get_broadcast_repo),
    stream_key_repo=Depends(get_stream_key_repo),
):
    if payload.status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {VALID_STATUSES}")

    use_case = SetTournamentStatusUseCase(repo, broadcast_repo, stream_key_repo)
    try:
        use_case.execute(tournament_id, payload.status)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    return {"id": tournament_id, "status": payload.status}

@router.delete("/tournaments/{tournament_id}", status_code=200,
               dependencies=[Depends(require_operator("tournament:delete"))])
def delete_tournament_endpoint(
    tournament_id: str,
    repo: TournamentPort = Depends(get_tournament_repo),
    broadcast_repo=Depends(get_broadcast_repo),
    stream_key_repo=Depends(get_stream_key_repo),
):
    t_ref = db.collection("tournaments").document(tournament_id)
    t_doc = t_ref.get()
    if not t_doc.exists:
        raise HTTPException(status_code=404, detail="Tournament not found")

    # Linked data first, the tournament doc last: if anything fails part-way
    # the tournament still exists and the delete can simply be run again.
    try:
        removed = _delete_tournament_data(tournament_id, t_doc.to_dict() or {})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Deleting the tournament's data failed part-way. The tournament itself was kept, so you can run the delete again. ({exc})")

    # Broadcasts, stream-key dates and the tournament doc itself.
    use_case = DeleteTournamentUseCase(repo, broadcast_repo, stream_key_repo)
    try:
        use_case.execute(tournament_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"message": "Tournament deleted.", "removed": removed}


def _delete_doc_tree(doc_ref) -> int:
    """Deletes a document and every subcollection under it. Returns docs deleted."""
    count = 0
    for sub in doc_ref.collections():
        count += _delete_collection_tree(sub)
    doc_ref.delete()
    return count + 1


def _delete_collection_tree(col_ref) -> int:
    """
    Deletes every document in a collection, recursively. list_documents()
    also returns "missing" parents that only hold subcollections, which
    stream() would skip.
    """
    count = 0
    batch, pending = db.batch(), 0
    for doc_ref in col_ref.list_documents():
        for sub in doc_ref.collections():
            count += _delete_collection_tree(sub)
        batch.delete(doc_ref)
        pending += 1
        if pending >= 400:
            batch.commit()
            count += pending
            batch, pending = db.batch(), 0
    if pending:
        batch.commit()
        count += pending
    return count


def _delete_tournament_data(tournament_id: str, data: dict) -> Dict[str, int]:
    """
    Everything a tournament owns besides its own doc and broadcasts:
      - all subcollections of tournaments/{id} (registrations,
        division_rosters, official_registrations, brackets, meta, … —
        found dynamically, so new ones are covered automatically)
      - tournament_categories/{id}
      - its matches in sports/{sport}/disciplines/{discipline}/matches
    """
    t_ref = db.collection("tournaments").document(tournament_id)
    removed: Dict[str, int] = {}

    for sub in t_ref.collections():
        removed[sub.id] = _delete_collection_tree(sub)

    cat_ref = db.collection("tournament_categories").document(tournament_id)
    if cat_ref.get().exists or list(cat_ref.collections()):
        removed["tournament_categories"] = _delete_doc_tree(cat_ref)

    sport = (data.get("sport") or "").lower()
    discipline = (data.get("discipline") or "").lower()
    if sport and discipline:
        matches = (
            db.collection("sports").document(sport)
            .collection("disciplines").document(discipline)
            .collection("matches")
            .where("tournamentId", "==", tournament_id)
        )
        removed["matches"] = sum(_delete_doc_tree(d.reference) for d in matches.stream())
    # Copies kept outside this tournament: equipment schedules and operators'
    # free/selected lists.
    removed.update(remove_tournament_from_inventory(tournament_id))
    removed.update(remove_tournament_from_operators(tournament_id))
    removed["documentFiles"] = delete_all_document_files(tournament_id)
    return removed

def normalize_name(value: str) -> str:
    """Lowercase and strip diacritics, e.g. 'Vidinská' -> 'vidinska'."""
    decomposed = unicodedata.normalize("NFD", value)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return stripped.lower().strip()


@router.post("/athletes", status_code=status.HTTP_201_CREATED)
async def create_athlete_endpoint(payload: CreateAthleteRequest, user: Optional[dict] = Depends(get_current_user)):
    admin_club_id = get_admin_club_id(user)
    if not admin_club_id:
        raise HTTPException(status_code=403, detail="Requires an ADMIN role in a club.")

    club_doc = db.collection("clubs").document(admin_club_id).get()
    club_data = club_doc.to_dict() if club_doc.exists else {}
    club_name = club_data.get("name", "")
    club_sport = club_data.get("sport")
    if not club_sport:
        raise HTTPException(status_code=500, detail="Club has no sport configured.")

    try:
        birth_dt = datetime.strptime(payload.birthday, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid birthday format. Expected YYYY-MM-DD.")

    if payload.isPara and payload.paraCategory not in PARA_CATEGORIES:
        raise HTTPException(status_code=400, detail="A valid para category is required when isPara is set.")

    sport_entry = {
        "rank": payload.rank,
        "clubId": admin_club_id,
        "clubName": club_name,
        "isPara": payload.isPara,
    }
    if payload.isPara and payload.paraCategory:
        sport_entry["paraCategory"] = payload.paraCategory

    association_id = (payload.associationId or "").strip()
    if association_id:
        sport_entry["associationId"] = association_id

    apply_roles(sport_entry, payload.roles, payload.roleDetails)

    athlete_data = {
        "firstName": normalize_name(payload.firstName),
        "lastName": normalize_name(payload.lastName),
        # Preserve original casing/diacritics for display + edit prefill.
        "firstNameDisplay": payload.firstName.strip(),
        "lastNameDisplay": payload.lastName.strip(),
        "displayName": f"{payload.firstName} {payload.lastName}",
        "gender": payload.gender.lower(),
        "birthday": birth_dt,
        "country": payload.country.upper(),
        "sports": {
            club_sport: sport_entry,
        },
        "createdAt": firestore.SERVER_TIMESTAMP,
    }
    _, doc_ref = db.collection("athletes").add(athlete_data)
    return {"id": doc_ref.id, "message": "Athlete created successfully"}


# ── SCHEMAS ────────────────────────────────────────────────────────────
class CreateTokenRequest(BaseModel):
    token: Optional[str] = None          # optional custom name; becomes the doc id
    role: str
    clubId: str
    clubName: Optional[str] = ""
    expiresAt: Optional[datetime] = None


# ── ENDPOINTS ──────────────────────────────────────────────────────────
@router.post("/tokens", status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(require_operator("token:create"))])
def create_token_endpoint(payload: CreateTokenRequest):
    token_id = (payload.token or "").strip() or secrets.token_urlsafe(12)

    token_ref = db.collection("permission_tokens").document(token_id)
    if token_ref.get().exists:
        raise HTTPException(status_code=409, detail="A token with this name already exists.")

    token_ref.set({
        "clubId": payload.clubId,
        "clubName": payload.clubName or "",
        "role": payload.role,
        "permissions": [],
        "expiresAt": payload.expiresAt.isoformat() if payload.expiresAt else None,
        "createdAt": firestore.SERVER_TIMESTAMP,
    })

    return {"token": token_id, "message": "Token created successfully"}


@router.get("/tokens/paginated",
            dependencies=[Depends(require_operator("token:view"))])
def list_tokens_paginated(
    limit: int = Query(5, ge=1, le=50),
    offset: int = Query(0, ge=0),
):
    query = (
        db.collection("permission_tokens")
        .order_by("createdAt", direction=firestore.Query.DESCENDING)
        .offset(offset)
        .limit(limit)
    )
    tokens = []
    for doc in query.stream():
        data = doc.to_dict()
        tokens.append({
            "token": doc.id,
            "role": data.get("role"),
            "clubId": data.get("clubId"),
            "clubName": data.get("clubName", ""),
            "expiresAt": data.get("expiresAt"),
        })

    return {
        "tokens": tokens,
        "has_more": len(tokens) == limit,
        "next_offset": offset + len(tokens),
    }

# ═══════════════════════════════════════════════════════════════════════════
# TOURNAMENT OFFICIALS — coaches / referees
# ═══════════════════════════════════════════════════════════════════════════
# Registering coaches/referees on a tournament, putting them on matches,
# and their coaching/refereeing stats. Roles themselves live on the
# athlete profile (infrastructure/athlete_roles.py).
#
# DATA MODEL
# ──────────
# tournaments/{tid}/official_registrations/{role}_{athleteId}
#     tournamentId, role ("coach" | "referee"), athleteId, name,
#     clubId, clubName, country, associationId, licenseId, level,
#     status ("active" | "withdrawn"), registeredBy ("club" | "staff"),
#     registeredAt, withdrawnAt
#
# One collection for every official role, so adding e.g. "doctor" or
# "team_manager" later is a new entry in athlete_roles.VALID_ROLES, not a new
# collection. Kept separate from `registrations` on purpose: officials are not
# category entries and must never show up in brackets, categoryCounts or
# weigh-in sheets.
#
# Match docs (sports/{s}/disciplines/{d}/matches/{id}) gain:
#     blue.coach / red.coach = {athleteId, name, clubId, clubName}
#     coachIds   = [athleteId, ...]          ← flat, for array_contains stats
#     referees   = [{athleteId, name, ...}]  ← [0] is the centre referee
#     refereeIds = [athleteId, ...]
#
# INDEXES: the stats endpoints use collection-group queries on "matches".
# Enable collection-group scope for the single-field indexes on
# `coachIds` and `refereeIds` (array-contains) in the Firestore console —
# the first call logs a link that creates them.

OFFICIALS = "official_registrations"
OFFICIAL_DECIDED_STATUSES = ("done", "walkover", "completed")

def _tournament_ref(tournament_id: str):
    return db.collection("tournaments").document(tournament_id)


def _official_ref(tournament_id: str, role: str, athlete_id: str):
    return _tournament_ref(tournament_id).collection(OFFICIALS).document(f"{role}_{athlete_id}")


def _display_name(a: dict) -> str:
    return a.get("displayName") or f"{a.get('firstName', '')} {a.get('lastName', '')}".strip()


def _check_role(role: str, club_facing: bool) -> str:
    role = (role or "").strip().lower()
    if role not in TOURNAMENT_OFFICIAL_ROLES:
        raise HTTPException(status_code=400, detail=f"role must be one of {list(TOURNAMENT_OFFICIAL_ROLES)}")
    if club_facing and role not in CLUB_REGISTRABLE_ROLES:
        raise HTTPException(status_code=403, detail=f"{ROLE_LABELS[role]}s are assigned by tournament staff.")
    return role


# ── TOURNAMENT OFFICIAL REGISTRATION ─────────────────────────────────────

class RegisterOfficialRequest(BaseModel):
    athleteId: str
    role: str = ROLE_COACH


def _execute_official_register(
    tournament_id: str, role: str, athlete_id: str,
    requesting_club_id: Optional[str], enforce_club: bool,
) -> None:
    t_doc = _tournament_ref(tournament_id).get()
    if not t_doc.exists:
        raise HTTPException(status_code=404, detail="Tournament not found.")
    sport = (t_doc.to_dict() or {}).get("sport")

    a_doc = db.collection("athletes").document(athlete_id).get()
    if not a_doc.exists:
        raise HTTPException(status_code=404, detail=f"Athlete {athlete_id} not found.")
    athlete = a_doc.to_dict() or {}
    sport_data = sport_data_of(athlete, sport)

    if enforce_club and sport_data.get("clubId") != requesting_club_id:
        raise HTTPException(status_code=403, detail="You can only register people from your own club.")
    # Role check applies to staff too: a referee slot must point at someone
    # who actually holds referee status on their profile.
    if not has_role(sport_data, role):
        raise HTTPException(
            status_code=400,
            detail=f"{_display_name(athlete)} does not have {ROLE_LABELS[role]} status on their profile.",
        )

    details = role_details_of(sport_data, role)
    reg_ref = _official_ref(tournament_id, role, athlete_id)
    doc = {
        "tournamentId": tournament_id,
        "role": role,
        "athleteId": athlete_id,
        "name": _display_name(athlete),
        "clubId": sport_data.get("clubId"),
        "clubName": sport_data.get("clubName"),
        "country": athlete.get("country"),
        "associationId": sport_data.get("associationId"),
        "licenseId": details.get("licenseId"),
        "level": details.get("level"),
        "status": "active",
        "registeredBy": "club" if enforce_club else "staff",
        "registeredAt": firestore.SERVER_TIMESTAMP,
    }

    transaction = db.transaction()

    @firestore.transactional
    def _register(tx):
        existing = reg_ref.get(transaction=tx)
        if existing.exists and existing.to_dict().get("status", "active") == "active":
            raise HTTPException(status_code=409, detail=f"Already registered as {ROLE_LABELS[role].lower()}.")
        tx.set(reg_ref, doc)

    try:
        _register(transaction)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Registration failed: {exc}")


def _execute_official_remove(
    tournament_id: str, role: str, athlete_id: str,
    requesting_club_id: Optional[str], enforce_club: bool,
) -> None:
    reg_ref = _official_ref(tournament_id, role, athlete_id)
    transaction = db.transaction()

    @firestore.transactional
    def _remove(tx):
        snap = reg_ref.get(transaction=tx)
        if not snap.exists or snap.to_dict().get("status", "active") != "active":
            raise HTTPException(status_code=404, detail="Registration not found.")
        if enforce_club and snap.to_dict().get("clubId") != requesting_club_id:
            raise HTTPException(status_code=403, detail="You can only remove people from your own club.")
        tx.set(reg_ref, {"status": "withdrawn", "withdrawnAt": firestore.SERVER_TIMESTAMP}, merge=True)

    try:
        _remove(transaction)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Remove failed: {exc}")


@router.get("/tournaments/{tournament_id}/officials")
def list_tournament_officials(tournament_id: str, role: Optional[str] = Query(None)):
    """Public list (same visibility as division rosters)."""
    out = []
    for d in _tournament_ref(tournament_id).collection(OFFICIALS).stream():
        o = d.to_dict() or {}
        if o.get("status", "active") != "active":
            continue
        if role and o.get("role") != role:
            continue
        out.append({k: o.get(k) for k in (
            "athleteId", "role", "name", "clubId", "clubName", "country", "licenseId", "level",
        )})
    out.sort(key=lambda o: ((o.get("clubName") or "").lower(), (o.get("name") or "").lower()))
    return {"tournamentId": tournament_id, "officials": out}


@router.post("/tournaments/{tournament_id}/officials", status_code=status.HTTP_201_CREATED)
def register_official_endpoint(
    tournament_id: str,
    payload: RegisterOfficialRequest,
    user: Optional[dict] = Depends(get_current_user),
):
    admin_club_id = get_admin_club_id(user)
    if not admin_club_id:
        raise HTTPException(status_code=403, detail="Requires an ADMIN role in a club.")
    role = _check_role(payload.role, club_facing=True)
    _check_registration_window(tournament_id)
    _execute_official_register(tournament_id, role, payload.athleteId, admin_club_id, enforce_club=True)
    return {"message": f"{ROLE_LABELS[role]} registered"}


@router.post("/tournaments/{tournament_id}/officials/admin-add", status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(require_operator("registrations:manage"))])
def admin_register_official_endpoint(tournament_id: str, payload: RegisterOfficialRequest):
    role = _check_role(payload.role, club_facing=False)
    _execute_official_register(tournament_id, role, payload.athleteId, None, enforce_club=False)
    return {"message": f"{ROLE_LABELS[role]} registered"}


@router.delete("/tournaments/{tournament_id}/officials/{role}/{athlete_id}")
def remove_official_endpoint(
    tournament_id: str, role: str, athlete_id: str,
    user: Optional[dict] = Depends(get_current_user),
):
    admin_club_id = get_admin_club_id(user)
    if not admin_club_id:
        raise HTTPException(status_code=403, detail="Requires an ADMIN role in a club.")
    role = _check_role(role, club_facing=True)
    _check_tournament_not_started(tournament_id)
    _execute_official_remove(tournament_id, role, athlete_id, admin_club_id, enforce_club=True)
    return {"message": "Registration removed"}


@router.delete("/tournaments/{tournament_id}/officials/admin-remove/{role}/{athlete_id}",
               dependencies=[Depends(require_operator("registrations:manage"))])
def admin_remove_official_endpoint(tournament_id: str, role: str, athlete_id: str):
    role = _check_role(role, club_facing=False)
    _execute_official_remove(tournament_id, role, athlete_id, None, enforce_club=False)
    return {"message": "Registration removed"}


# ── MATCH OFFICIALS ──────────────────────────────────────────────────────
# Fields you leave out are untouched; fields sent as null are cleared.

class MatchOfficialsRequest(BaseModel):
    blueCoachId: Optional[str] = None
    redCoachId: Optional[str] = None
    refereeIds: Optional[List[str]] = None  # [0] = centre referee


def _active_official(tournament_id: str, role: str, athlete_id: str) -> dict:
    snap = _official_ref(tournament_id, role, athlete_id).get()
    if not snap.exists or snap.to_dict().get("status", "active") != "active":
        raise HTTPException(
            status_code=400,
            detail=f"{athlete_id} is not registered as {ROLE_LABELS[role].lower()} for this tournament.",
        )
    return snap.to_dict()


def _official_ref_payload(o: dict) -> dict:
    return {"athleteId": o.get("athleteId"), "name": o.get("name"),
            "clubId": o.get("clubId"), "clubName": o.get("clubName")}


@router.patch("/matches/{sport}/{discipline}/{match_id}/officials",
              dependencies=[Depends(require_operator("matches:manage"))])
def set_match_officials_endpoint(sport: str, discipline: str, match_id: str, payload: MatchOfficialsRequest):
    match_ref = (
        db.collection("sports").document(sport)
        .collection("disciplines").document(discipline)
        .collection("matches").document(match_id)
    )
    snap = match_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Match not found")
    m = snap.to_dict() or {}
    tournament_id = m.get("tournamentId")
    sent = getattr(payload, "model_fields_set", None) or getattr(payload, "__fields_set__", set())

    update: Dict = {}
    coaches = {c: (m.get(c) or {}).get("coach") for c in ("blue", "red")}

    for corner, field in (("blue", "blueCoachId"), ("red", "redCoachId")):
        if field not in sent:
            continue
        athlete_id = getattr(payload, field)
        if m.get(corner) is None:
            if athlete_id:
                raise HTTPException(status_code=400, detail=f"This match has no {corner} corner.")
            continue
        if athlete_id:
            coach = _official_ref_payload(_active_official(tournament_id, ROLE_COACH, athlete_id))
            update[f"{corner}.coach"] = coach
        else:
            coach = None
            update[f"{corner}.coach"] = firestore.DELETE_FIELD
        coaches[corner] = coach

    if {"blueCoachId", "redCoachId"} & set(sent):
        update["coachIds"] = list(dict.fromkeys(c["athleteId"] for c in coaches.values() if c))

    if "refereeIds" in sent:
        ids = list(dict.fromkeys(payload.refereeIds or []))
        update["referees"] = [_official_ref_payload(_active_official(tournament_id, ROLE_REFEREE, a)) for a in ids]
        update["refereeIds"] = ids

    if not update:
        raise HTTPException(status_code=400, detail="Nothing to update.")
    match_ref.update(update)
    return {"message": "Match officials updated"}


# ── STATS ────────────────────────────────────────────────────────────────

def _official_stats(athlete_id: str) -> dict:
    coaching = {"matches": 0, "decided": 0, "wins": 0, "losses": 0, "rankedMatches": 0}
    refereeing = {"matches": 0, "asCentreReferee": 0, "rankedMatches": 0}
    by_tournament: Dict[str, dict] = {}

    def _t(m: dict) -> dict:
        tid = m.get("tournamentId") or "unknown"
        return by_tournament.setdefault(tid, {
            "tournamentId": tid, "tournamentName": m.get("tournamentName"),
            "coached": 0, "wins": 0, "losses": 0, "refereed": 0,
        })

    for d in db.collection_group("matches").where("coachIds", "array_contains", athlete_id).stream():
        m = d.to_dict() or {}
        t = _t(m)
        coaching["matches"] += 1
        t["coached"] += 1
        if m.get("isRanked", True):
            coaching["rankedMatches"] += 1
        winner = m.get("winnerEntryId")
        if m.get("status") not in OFFICIAL_DECIDED_STATUSES or not winner:
            continue
        coaching["decided"] += 1
        for corner in ("blue", "red"):
            c = m.get(corner) or {}
            if (c.get("coach") or {}).get("athleteId") != athlete_id:
                continue
            key = "wins" if c.get("entryId") == winner else "losses"
            coaching[key] += 1
            t[key] += 1

    for d in db.collection_group("matches").where("refereeIds", "array_contains", athlete_id).stream():
        m = d.to_dict() or {}
        refereeing["matches"] += 1
        _t(m)["refereed"] += 1
        if m.get("isRanked", True):
            refereeing["rankedMatches"] += 1
        if (m.get("refereeIds") or [None])[0] == athlete_id:
            refereeing["asCentreReferee"] += 1

    played = coaching["wins"] + coaching["losses"]
    coaching["winRate"] = round(coaching["wins"] / played, 3) if played else None
    coaching["tournaments"] = sum(1 for t in by_tournament.values() if t["coached"])
    refereeing["tournaments"] = sum(1 for t in by_tournament.values() if t["refereed"])

    return {
        "athleteId": athlete_id,
        "coaching": coaching,
        "refereeing": refereeing,
        "tournaments": sorted(by_tournament.values(), key=lambda t: (t["tournamentName"] or "")),
    }


@router.get("/athletes/{athlete_id}/official-stats")
def athlete_official_stats_endpoint(athlete_id: str, user: Optional[dict] = Depends(get_current_user)):
    """Club admins: stats for people in their own club."""
    admin_club_id = get_admin_club_id(user)
    if not admin_club_id:
        raise HTTPException(status_code=403, detail="Requires an ADMIN role in a club.")
    club_doc = db.collection("clubs").document(admin_club_id).get()
    club_sport = (club_doc.to_dict() or {}).get("sport") if club_doc.exists else None

    a_doc = db.collection("athletes").document(athlete_id).get()
    if not a_doc.exists:
        raise HTTPException(status_code=404, detail="Athlete not found.")
    if sport_data_of(a_doc.to_dict(), club_sport).get("clubId") != admin_club_id:
        raise HTTPException(status_code=403, detail="You can only view people from your own club.")
    return _official_stats(athlete_id)


@router.get("/admin/athletes/{athlete_id}/official-stats",
            dependencies=[Depends(require_operator("registrations:manage"))])
def admin_athlete_official_stats_endpoint(athlete_id: str):
    return _official_stats(athlete_id)