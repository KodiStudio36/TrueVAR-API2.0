"""View model for the public tournament page (templates/tournament.html)
and its calendar download.

Everything the page header, status bar and info block show is worked out
here from the raw tournaments/{id} document, so the template only prints
values. Times are shown in the venue time zone (Europe/Bratislava), not
UTC: stored times are UTC, and the form note in tournament_create.html
says so.

Organiser-supplied details live in tournaments/{id}.settings.info (see
TournamentInfo in api_router.py). Every key is optional; a missing one
shows as "To be announced" on the page.

Documents come from tournaments/{id}/documents (files in Firebase Storage,
see tournament_documents.py); downloading them needs a login.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote_plus

from infrastructure.tournament_documents import list_documents
from infrastructure.firebase_client import init_firestore
from infrastructure.routers.dashboard_router import (
    MONTH_ABBR,
    _discipline_color,
    _discipline_label,
    _local_datetime,
)

# Calendar entries need an end; the event's real end isn't stored.
DEFAULT_EVENT_HOURS = 8
# Status bar turns to "closing soon" inside this window.
CLOSING_SOON = timedelta(days=3)

INFO_KEYS = (
    "organizer", "venue", "address", "mapUrl",
    "contactName", "contactEmail", "contactPhone",
)
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _date_long(d: datetime) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d.day} {MONTH_ABBR[d.month - 1]} {d.year}"


def _utc_compact(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def raw_tournament(tournament_id: str) -> dict:
    try:
        return init_firestore().collection("tournaments").document(tournament_id).get().to_dict() or {}
    except Exception:
        return {}


def _clean_info(settings: dict, location: str) -> dict:
    raw = settings.get("info") or {}
    info = {k: str(raw.get(k) or "").strip() for k in INFO_KEYS}
    # No explicit map link → a Maps search for the address (or the venue + city).
    query = ", ".join(p for p in (info["venue"], info["address"] or location) if p and p != "TBD")
    if not info["mapUrl"] and query:
        info["mapUrl"] = "https://www.google.com/maps/search/?api=1&query=" + quote_plus(query)
    if info["mapUrl"] and not info["mapUrl"].lower().startswith(("http://", "https://")):
        info["mapUrl"] = ""
    info["phoneHref"] = "".join(c for c in info["contactPhone"] if c.isdigit() or c == "+")
    info["any"] = any(info[k] for k in INFO_KEYS if k != "mapUrl")
    return info


def _documents(tournament_id: str) -> list:
    """Files from tournaments/{id}/documents (see tournament_documents.py).
    The url is our own login-gated download route, never the bucket."""
    return [
        {"name": d["name"], "kind": d["kind"], "size": d["size"], "auto": d["auto"],
         "url": f"/tournaments/{tournament_id}/documents/{d['id']}"}
        for d in list_documents(tournament_id)
    ]


def build_public_view(tournament_id: str, tournament, page_url: str = "", raw: Optional[dict] = None) -> dict:
    raw = raw if raw is not None else raw_tournament(tournament_id)
    settings = raw.get("settings") or getattr(tournament, "settings", None) or {}
    now = datetime.now(timezone.utc)

    start = _local_datetime(raw.get("dateTime") or getattr(tournament, "dateTime", None))
    end = start + timedelta(hours=DEFAULT_EVENT_HOURS) if start else None
    deadline = _local_datetime(settings.get("registrationDeadline"))

    location = (raw.get("location") or getattr(tournament, "location", "") or "TBD").strip()
    discipline = raw.get("discipline") or getattr(tournament, "discipline", "") or ""
    courts = raw.get("courtNum") or getattr(tournament, "courtNum", 0) or 0
    venue_word = (settings.get("venueName") or "Court").strip()
    reg_open = bool(raw.get("isRegistrationOpen", getattr(tournament, "isRegistrationOpen", False)))
    external_url = settings.get("externalRegistrationUrl") or ""

    try:
        max_entries = int(settings.get("maxEntries") or 0) or None
    except (TypeError, ValueError):
        max_entries = None

    # Multi-day events are split into one tournament per day (splitGroup).
    split = raw.get("splitGroup") or {}
    days = [
        {"id": tid, "day": i + 1, "current": tid == tournament_id}
        for i, tid in enumerate(split.get("tournamentIds") or [])
    ]

    # ── Status (the server's first guess; the page's script keeps it live) ──
    local_today = now.astimezone(start.tzinfo).date() if start else None
    if start and local_today > start.date():
        phase = "finished"
    elif start and (now >= start or local_today == start.date()):
        phase = "today"
    elif reg_open and deadline and now > deadline:
        phase = "closed"
    elif reg_open:
        phase = "closing" if deadline and deadline - now <= CLOSING_SOON else "open"
    elif external_url:
        phase = "external"
    else:
        phase = "none"

    info = _clean_info(settings, location)
    title = raw.get("title") or getattr(tournament, "title", "") or "Tournament"
    date_part = _date_long(start) if start else "Date TBD"

    return {
        "title": title,
        "sport": (raw.get("sport") or getattr(tournament, "sport", "") or "").title(),
        "discipline": _discipline_label(discipline) if discipline else "",
        "color": _discipline_color(discipline),
        "location": location,
        "courts": f"{courts} {venue_word}{'s' if courts != 1 and not venue_word.endswith('s') else ''}" if courts else "",
        "stream": bool(settings.get("isStream")),
        "start": {
            "day": start.day, "month": MONTH_ABBR[start.month - 1], "year": start.year,
            "weekday": WEEKDAYS[start.weekday()], "time": start.strftime("%H:%M"),
            "tz": start.tzname() or "", "label": date_part,
            "iso": start.astimezone(timezone.utc).isoformat(),
        } if start else None,
        "deadline": {
            "date": _date_long(deadline),
            "label": f"{_date_long(deadline)}, {deadline.strftime('%H:%M')} {deadline.tzname() or ''}".strip(),
            "iso": deadline.astimezone(timezone.utc).isoformat(),
        } if deadline else None,
        "phase": phase,
        "regOpen": reg_open,
        "externalUrl": external_url,
        "maxEntries": max_entries,
        "split": {"day": split.get("day"), "days": split.get("days") or len(days), "list": days} if days else None,
        "info": info,
        "documents": _documents(tournament_id),
        "calendar": {
            "google": (
                "https://calendar.google.com/calendar/render?action=TEMPLATE"
                f"&text={quote_plus(title)}&dates={_utc_compact(start)}/{_utc_compact(end)}"
                f"&location={quote_plus(', '.join(p for p in (info['venue'], info['address'] or location) if p))}"
                f"&details={quote_plus(page_url)}"
            ) if start else "",
        },
        "description": " · ".join(p for p in (
            date_part + (f", {start.strftime('%H:%M')}" if start else ""),
            location,
            _discipline_label(discipline) if discipline else "",
            "Registration open" if phase in ("open", "closing") else "",
        ) if p),
    }


def _ics_escape(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def build_ics(tournament_id: str, view: dict, page_url: str) -> Optional[str]:
    """One VEVENT in UTC. None when the tournament has no date yet."""
    if not view.get("start"):
        return None
    start = datetime.fromisoformat(view["start"]["iso"])
    end = start + timedelta(hours=DEFAULT_EVENT_HOURS)
    info = view["info"]
    where = ", ".join(p for p in (info["venue"], info["address"] or view["location"]) if p)
    desc = "\n".join(p for p in (
        view["description"],
        f"Registration deadline: {view['deadline']['label']}" if view.get("deadline") else "",
        page_url,
    ) if p)
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//TrueVAR//Tournaments//EN", "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        f"UID:{tournament_id}@truevar",
        f"DTSTAMP:{_utc_compact(datetime.now(timezone.utc))}",
        f"DTSTART:{_utc_compact(start)}",
        f"DTEND:{_utc_compact(end)}",
        f"SUMMARY:{_ics_escape(view['title'])}",
        f"LOCATION:{_ics_escape(where)}",
        f"DESCRIPTION:{_ics_escape(desc)}",
        f"URL:{page_url}",
        "END:VEVENT", "END:VCALENDAR",
    ]
    return "\r\n".join(lines) + "\r\n"
