"""
infrastructure/routers/youtube_router.py
──────────────────────────────────────────
Mount this router in your main FastAPI app.  It provides:

  GET  /youtube/auth                    → redirect to Google OAuth
  GET  /youtube/callback                → handle OAuth return
  GET  /api/youtube/status              → is a YouTube account connected?
  POST /api/youtube/schedule/{t_id}     → schedule streams for a tournament
  GET  /api/tournaments/{t_id}/broadcasts → list stored broadcasts

  GET    /api/stream-keys               → list all stored stream keys
  POST   /api/stream-keys               → add a stream key
  DELETE /api/stream-keys/{key_id}      → remove a stream key

  POST /api/youtube/stream-position     → current video position of a
                                          court's live stream (court devices)
  POST /api/youtube/stream-sync         → court reports how much video its
                                          OBS has sent (Stream Clock ping)

In main.py:
    from infrastructure.routers.youtube_router import router as yt_router
    app.include_router(yt_router)
"""

import base64
import json
import os
import secrets
from typing import Optional, List
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from adapters.database.firebase_stream_key_repository import FirebaseStreamKeyRepository
from adapters.database.firebase_tournament_repository import FirebaseTournamentRepository
from domain.entities import StreamKey
from domain.ports.tournament_port import TournamentPort
from infrastructure.firebase_client import init_firestore
from infrastructure.routers.operator_auth import (
    OperatorForbiddenError, operator_has_permission, require_operator,
)
from services.youtube_service import YouTubeService, build_auth_url, exchange_code_for_tokens
from usecases.youtube_usecase import (
    AddStreamKeyUseCase,
    DeleteStreamKeyUseCase,
    GetStreamKeysUseCase,
    ScheduleStreamsUseCase,
)
from fastapi import File, UploadFile
from typing import List, Optional
from usecases.youtube_usecase import ThumbnailData

router = APIRouter()

# Every route here except the two court-device ones (stream-position /
# stream-sync, which check X-Internal-Secret) is for operators only.
#   broadcasts:manage  — connect/disconnect YouTube, schedule, list broadcasts
#                        (TCO/TOO on their tournaments, TOS everywhere)
#   stream_keys:manage — the RTMP stream keys themselves (TOS only)
BROADCASTS = [Depends(require_operator("broadcasts:manage"))]
STREAM_KEYS = [Depends(require_operator("stream_keys:manage"))]

# OAuth `state` = base64(json{tournament_id, nonce}); the nonce is also put
# in this short-lived cookie and must match on the callback, so a callback
# the operator didn't start themselves (someone else's Google code) is
# refused instead of replacing the channel credentials.
OAUTH_STATE_COOKIE = "yt_oauth_state"
OAUTH_STATE_MAX_AGE = 600  # seconds to finish Google's consent screen

# Resolved once at module load; safe for single-process servers.
REDIRECT_URI: str = os.getenv(
    "YOUTUBE_REDIRECT_URI", "https://truevar.eu/youtube/callback"
)


# ── Dependency helpers ────────────────────────────────────────────────────────

def _db():
    return init_firestore()


def get_stream_key_repo(db=Depends(_db)) -> FirebaseStreamKeyRepository:
    return FirebaseStreamKeyRepository(db)


def get_tournament_repo(db=Depends(_db)) -> FirebaseTournamentRepository:
    return FirebaseTournamentRepository(db)


# ══════════════════════════════════════════════════════════════════════════════
# OAuth endpoints
# ══════════════════════════════════════════════════════════════════════════════

def _require_tournament_broadcasts(request: Request, tournament_id: str) -> None:
    """The tournament here is a query param / inside `state`, not a path
    param, so require_operator can't scope TCO/TOO to it by itself."""
    operator = getattr(request.state, "operator", None)
    if not operator or not operator_has_permission(operator, "broadcasts:manage", tournament_id):
        raise OperatorForbiddenError("You can't manage broadcasts for this tournament.")


def _encode_state(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def _decode_state(state: str) -> dict:
    padding = -len(state) % 4
    return json.loads(base64.urlsafe_b64decode(state + "=" * padding).decode())


@router.get("/youtube/auth", tags=["YouTube OAuth"], dependencies=BROADCASTS)
async def youtube_auth(
    request: Request,
    tournament_id: str = Query(..., description="Tournament to return to after auth"),
):
    """
    Redirect the browser to Google's OAuth consent screen.
    The tournament_id and a one-time nonce travel in `state`; the nonce is
    also set as a cookie and checked in the callback.
    """
    _require_tournament_broadcasts(request, tournament_id)
    nonce = secrets.token_urlsafe(32)
    state = _encode_state({"tournament_id": tournament_id, "nonce": nonce})
    res = RedirectResponse(build_auth_url(REDIRECT_URI, state))
    res.set_cookie(
        OAUTH_STATE_COOKIE, nonce, max_age=OAUTH_STATE_MAX_AGE, path="/youtube",
        httponly=True, secure=REDIRECT_URI.startswith("https://"), samesite="lax",
    )
    return res


@router.get("/youtube/callback", tags=["YouTube OAuth"], dependencies=BROADCASTS)
async def youtube_callback(
    request: Request,
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    db=Depends(_db),
):
    """
    Google redirects here after the user grants (or denies) access.
    Checks the state nonce, exchanges the auth code for tokens and stores
    them in Firestore.
    """
    expected_nonce = request.cookies.get(OAUTH_STATE_COOKIE)

    def _done(url: str) -> RedirectResponse:
        res = RedirectResponse(url)
        res.delete_cookie(OAUTH_STATE_COOKIE, path="/youtube")
        return res

    if error:
        return _done("/dashboard?msg=YouTube+authentication+was+denied")

    if not code or not state:
        raise HTTPException(status_code=400, detail="Missing code or state parameter.")

    try:
        state_data = _decode_state(state)
        tournament_id = str(state_data["tournament_id"])
        nonce = str(state_data["nonce"])
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed state parameter.")

    if not expected_nonce or not secrets.compare_digest(nonce, expected_nonce):
        # Not started from this browser, or older than OAUTH_STATE_MAX_AGE.
        # (A 400 on a non-/api page would just bounce to "/" — say why.)
        return _done("/dashboard?msg=YouTube+sign-in+expired+or+was+not+started+here.+Please+try+again.")
    _require_tournament_broadcasts(request, tournament_id)

    # Exchange code for tokens
    try:
        token_data = await exchange_code_for_tokens(code, REDIRECT_URI)
    except Exception:
        raise HTTPException(status_code=502, detail="Token exchange with Google failed.")

    if "error" in token_data:
        raise HTTPException(
            status_code=400,
            detail=f"Google token error: {token_data['error']}",
        )

    # Persist tokens (only token + refresh_token; client creds come from env)
    db.collection("youtube_auth").document("credentials").set({
        "token": token_data.get("access_token"),
        "refresh_token": token_data.get("refresh_token"),
    })

    return _done(
        f"/dashboard/tournaments/{quote(tournament_id, safe='')}?msg=YouTube+connected+successfully"
    )


# ══════════════════════════════════════════════════════════════════════════════
# YouTube Status
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/api/youtube/status", tags=["YouTube"], dependencies=BROADCASTS)
async def youtube_status(db=Depends(_db)):
    """Returns whether a YouTube account is currently linked."""
    doc = db.collection("youtube_auth").document("credentials").get()
    connected = doc.exists and bool((doc.to_dict() or {}).get("refresh_token"))
    return {"connected": connected}


@router.delete("/api/youtube/disconnect", tags=["YouTube"], dependencies=BROADCASTS)
async def youtube_disconnect(db=Depends(_db)):
    """Remove stored YouTube credentials."""
    db.collection("youtube_auth").document("credentials").delete()
    return {"message": "YouTube account disconnected."}


# ══════════════════════════════════════════════════════════════════════════════
# Schedule Streams
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/api/youtube/schedule/{tournament_id}", tags=["YouTube"], dependencies=BROADCASTS)
async def schedule_tournament_streams(
    tournament_id: str,
    thumbnails: Optional[List[UploadFile]] = File(None),
    stream_key_repo=Depends(get_stream_key_repo),
    tournament_repo: TournamentPort=Depends(get_tournament_repo),
    db=Depends(_db),
):
    tournament = tournament_repo.getTournament(tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    if tournament.status == "archived":
        raise HTTPException(status_code=409, detail="Cannot schedule streams for an archived tournament.")

    creds_doc = db.collection("youtube_auth").document("credentials").get()
    if not creds_doc.exists or not (creds_doc.to_dict() or {}).get("refresh_token"):
        raise HTTPException(status_code=401, detail="YouTube account is not connected.")

    # ── Read uploaded files into memory ──
    thumb_data_list = []
    if thumbnails:
        for tf in thumbnails:
            content = await tf.read()
            thumb_data_list.append(ThumbnailData(mimetype=tf.content_type, content=content))

    yt = YouTubeService(creds_doc.to_dict())

    try:
        result = ScheduleStreamsUseCase(
            tournament_repo=tournament_repo,
            stream_key_repo=stream_key_repo,
            youtube_service=yt,
        ).execute(tournament_id, thumbnails=thumb_data_list)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    db.collection("youtube_auth").document("credentials").update(yt.get_updated_credentials())

    # 1. Save detailed records in scheduled_broadcasts (for admin / stream keys)
    streams_map = {}
    playlist_id = None

    for b in result["broadcasts"]:
        db.collection("scheduled_broadcasts").add({
            "tournament_id": tournament_id,
            "court_number": b["court_number"],
            "broadcast_id": b["broadcast_id"],
            "stream_key": b["stream_key"],
            "playlist_id": b["playlist_id"],
            "title": b["title"],
            "youtube_url": b["youtube_url"],
        })

        # Build public stream object for court_N
        court_key = f"court_{b['court_number']}"
        streams_map[court_key] = {
            "youtubeUrl": b["youtube_url"]
        }
        if not playlist_id and b.get("playlist_id"):
            playlist_id = b["playlist_id"]

    # 2. Denormalize streams & playlistId into the tournament document
    db.collection("tournaments").document(tournament_id).update({
        "playlistId": playlist_id,
        "streams": streams_map
    })

    return result


# ══════════════════════════════════════════════════════════════════════════════
# Broadcasts (read)
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/api/tournaments/{tournament_id}/broadcasts", tags=["YouTube"], dependencies=BROADCASTS)
async def get_tournament_broadcasts(tournament_id: str, db=Depends(_db)):
    """List all previously scheduled broadcasts for a tournament."""
    docs = (
        db.collection("scheduled_broadcasts")
        .where("tournament_id", "==", tournament_id)
        .stream()
    )
    rows = []
    for doc in docs:
        data = doc.to_dict()
        rows.append(
            {
                "id": doc.id,
                "court_number": data.get("court_number"),
                "title": data.get("title"),
                "youtube_url": data.get("youtube_url"),
                "broadcast_id": data.get("broadcast_id"),
                "playlist_id": data.get("playlist_id"),
            }
        )
    rows.sort(key=lambda x: x.get("court_number") or 0)
    return rows


# ══════════════════════════════════════════════════════════════════════════════
# Stream Key management
# ══════════════════════════════════════════════════════════════════════════════

class AddStreamKeyRequest(BaseModel):
    stream_key: str
    stream_id: str
    label: str = ""


@router.get("/api/stream-keys", tags=["Stream Keys"], dependencies=STREAM_KEYS)
async def list_stream_keys(repo=Depends(get_stream_key_repo)):
    keys = GetStreamKeysUseCase(repo).execute()
    return [
        {
            "id": k.id,
            "label": k.label,
            "stream_key": k.stream_key,
            "stream_id": k.stream_id,
            "used_dates": k.used_dates,
        }
        for k in keys
    ]


@router.post("/api/stream-keys", status_code=201, tags=["Stream Keys"], dependencies=STREAM_KEYS)
async def add_stream_key(payload: AddStreamKeyRequest, repo=Depends(get_stream_key_repo)):
    AddStreamKeyUseCase(repo).execute(
        stream_key=payload.stream_key,
        stream_id=payload.stream_id,
        label=payload.label,
    )
    return {"message": "Stream key added."}


@router.delete("/api/stream-keys/{key_id}", status_code=204, tags=["Stream Keys"], dependencies=STREAM_KEYS)
async def delete_stream_key(key_id: str, repo=Depends(get_stream_key_repo)):
    DeleteStreamKeyUseCase(repo).execute(key_id)
    return {}


# ══════════════════════════════════════════════════════════════════════════════
# Stream position — "where in this court's YouTube video are we right now?"
# ══════════════════════════════════════════════════════════════════════════════
#
# Called by the court devices (Poomsae Control Panel plugin) every time a
# poomsae starts, so the app can later open the recording at that moment.
#
# YouTube has NO API that returns a live stream's current playback
# position, so it is computed here:
#
#     position = (now − broadcast.actualStartTime) − time the stream was down
#
#   • actualStartTime: liveBroadcasts.list (1 quota unit), cached per
#     broadcast — it never changes once the broadcast is live.
#   • time down: the broadcasts are set NOT to end on disconnect, so a
#     10-minute outage keeps the same video but those 10 minutes never
#     reach the recording — every later poomsae would be 10 min off. A
#     background monitor polls liveStreams.list for EVERY watched court's
#     stream in ONE call (1 unit per poll, however many courts) and records
#     each outage (streamStatus not "active"). Outages are persisted to
#     youtube_sync/{broadcastId}, so a server restart doesn't lose them.
#     During an outage the position stays frozen at the moment it dropped.
#
# Quota (10,000 units/day by default): one poll every
# YOUTUBE_SYNC_POLL_SECONDS (default 15 s) while any court has asked in
# the last 2 h ≈ 240 units/hour, plus ~1 unit per broadcast per day.
#
# Firestore reads are cached: the court → broadcast mapping for
# YOUTUBE_SYNC_MAPPING_TTL seconds (default 10 min), the OAuth credentials
# for 30 min. A request normally causes no Firestore read and no YouTube
# call at all.
#
# Auth: header X-Internal-Secret must equal env INTERNAL_SECRET (same
# secret the Cloud Functions calls use).
#
# Precision: ± one poll interval per outage, plus the camera → encoder →
# YouTube delay (YOUTUBE_SYNC_LATENCY_SECONDS, default 7, moves the start
# of the video back by it), and YOUTUBE_SYNC_LEAD_SECONDS, default 3, is
# subtracted from every position so a link starts just early.
#
# ENCODER CLOCK (preferred). The court's Stream Clock plugin (TrueVAR-core)
# polls its OBS for how much video it has actually sent, per OBS streaming
# session {id, start, duration, ended}, and
#   • pings POST /api/youtube/stream-sync every ~12 min and on every stream
#     start / stop / reconnect — sessions are merged into the clock and
#     persisted with the gaps in youtube_sync/{broadcastId};
#   • sends a snapshot of the sessions with every stream-position request.
# Then
#     position = Σ video sent by every session after actualStartTime
# which no short drop or reconnect can skew. Used whenever the request's
# snapshot has a running session; otherwise the wall-clock method above.
# With both, the response carries `drift` (encoder − wall), logged when
# above YOUTUBE_SYNC_DRIFT_WARN seconds (default 10).

import asyncio
import time
from datetime import datetime, timezone

from fastapi import Header

SYNC_POLL_SECONDS = float(os.getenv("YOUTUBE_SYNC_POLL_SECONDS", "15"))
SYNC_MAPPING_TTL = float(os.getenv("YOUTUBE_SYNC_MAPPING_TTL", "600"))
SYNC_LEAD_SECONDS = float(os.getenv("YOUTUBE_SYNC_LEAD_SECONDS", "3"))
# actualStartTime is when YouTube started RECEIVING; the frame that arrived
# then was filmed this many seconds earlier (camera → OBS → ingest). Video
# position 0 = actualStartTime − latency. Measured ~7 s (Ilyo Cup 2026).
SYNC_LATENCY_SECONDS = float(os.getenv("YOUTUBE_SYNC_LATENCY_SECONDS", "7"))
SYNC_DRIFT_WARN = float(os.getenv("YOUTUBE_SYNC_DRIFT_WARN", "10"))
SYNC_WATCH_SECONDS = 2 * 3600       # stop polling a court nobody asked about for 2 h
SYNC_CREDS_TTL = 1800


def _parse_iso(value) -> Optional[float]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _iso(ts: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else None


class _BroadcastClock:
    """Everything known about one court's broadcast: when it went live,
    which ingest stream feeds it, and every outage so far."""

    def __init__(self, broadcast_id: str):
        self.broadcast_id = broadcast_id
        self.stream_id: Optional[str] = None
        self.started_at: Optional[float] = None     # actualStartTime
        self.ended_at: Optional[float] = None       # actualEndTime
        self.gaps: list = []                        # [[from, to], …] closed outages
        self.down_since: Optional[float] = None     # open outage
        self.stream_status: Optional[str] = None
        self.last_asked: float = 0.0
        self.loaded = False                         # gaps read from Firestore
        self.sessions: dict = {}                    # OBS sessions: id -> {start, duration, ended}

    def lost_before(self, t: float) -> float:
        lost = sum(max(0.0, min(b, t) - a) for a, b in self.gaps if a < t)
        if self.down_since is not None and self.down_since < t:
            lost += t - self.down_since
        return lost

    def position_at(self, t: float) -> Optional[float]:
        if self.started_at is None or t < self.started_at:
            return None
        if self.ended_at is not None:
            t = min(t, self.ended_at)
        return max(0.0, (t - self.started_at) - self.lost_before(t))

    # ── encoder clock (Stream Clock sessions) ───────────────────────────
    @staticmethod
    def _clean_sessions(sessions) -> dict:
        out = {}
        for s in sessions or []:
            s = s if isinstance(s, dict) else s.model_dump()
            sid, start, dur = str(s.get("id") or ""), s.get("start"), s.get("duration")
            if sid and isinstance(start, (int, float)) and isinstance(dur, (int, float)) and dur >= 0:
                out[sid] = {"start": float(start), "duration": float(dur), "ended": bool(s.get("ended"))}
        return out

    def merge_sessions(self, sessions) -> bool:
        """Keeps the longest duration seen per session. True if anything
        new is worth persisting (a new session, it ended, or it grew)."""
        changed = False
        for sid, s in self._clean_sessions(sessions).items():
            cur = self.sessions.get(sid)
            if cur is None:
                self.sessions[sid] = s
                changed = True
                continue
            if s["duration"] > cur["duration"] + 0.5 or (s["ended"] and not cur["ended"]):
                changed = True
            cur["duration"] = max(cur["duration"], s["duration"])
            cur["ended"] = cur["ended"] or s["ended"]
        return changed

    def encoder_position_at(self, t: float, snapshot) -> Optional[float]:
        """
        Seconds of video YouTube recorded up to t, from what OBS sent. The
        snapshot (sessions as the court saw them at t) is exact for t and
        wins over what is stored; stored sessions fill in earlier ones the
        court no longer knows about (it restarted). A superseded session
        that never reported its end gets the wall-clock length of its
        interval (minus outages) if that's longer than its last report.
        """
        if self.started_at is None or t < self.started_at:
            return None
        if self.ended_at is not None:
            t = min(t, self.ended_at)
        snap = self._clean_sessions(snapshot)
        if not any(not s["ended"] for s in snap.values()):
            return None                    # OBS isn't streaming right now
        # The snapshot's durations ARE the moment — never clipped by t
        # (t may be the server's clock, the sessions' starts the court's).
        sessions = {**self.sessions, **snap}
        ordered = sorted((s["start"], sid, s) for sid, s in sessions.items() if sid in snap or s["start"] < t)
        total = 0.0
        for i, (start, sid, s) in enumerate(ordered):
            d = s["duration"]
            if sid not in snap:
                if not s["ended"] and i + 1 < len(ordered):
                    nxt = ordered[i + 1][0]
                    d = max(d, (nxt - start) - (self.lost_before(nxt) - self.lost_before(start)))
                d = min(d, t - start)
            before_live = min(d, max(0.0, self.started_at - start))
            total += d - before_live
        return max(0.0, total)


class StreamPositionService:
    def __init__(self):
        self._clocks: dict = {}          # broadcastId -> _BroadcastClock
        self._mapping: dict = {}         # (tournamentId, court) -> (broadcastId | None, fetched_at)
        self._client_at = 0.0
        self._yt = None
        self._monitor: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    # ── YouTube client (OAuth credentials from Firestore, cached) ───────
    def _youtube(self, db) -> YouTubeService:
        """YouTubeService from the stored OAuth credentials — rebuilt every
        SYNC_CREDS_TTL so the Firestore credentials doc isn't read per request.
        (The access token itself refreshes inside google-auth as needed.)"""
        if self._yt is not None and time.time() - self._client_at < SYNC_CREDS_TTL:
            return self._yt
        creds = db.collection("youtube_auth").document("credentials").get()
        if not creds.exists or not (creds.to_dict() or {}).get("refresh_token"):
            raise HTTPException(status_code=401, detail="YouTube account is not connected.")
        self._yt, self._client_at = YouTubeService(creds.to_dict()), time.time()
        self._save_refreshed_credentials(db)
        return self._yt

    def _save_refreshed_credentials(self, db):
        if self._yt is not None and hasattr(self._yt, "get_updated_credentials"):
            try:
                db.collection("youtube_auth").document("credentials").update(self._yt.get_updated_credentials())
            except Exception:
                pass

    # ── tournament + court → broadcast (Firestore, cached) ──────────────
    def _broadcast_for(self, db, tournament_id: str, court: str) -> Optional[str]:
        key = (tournament_id, str(court))
        cached = self._mapping.get(key)
        if cached and time.time() - cached[1] < SYNC_MAPPING_TTL:
            return cached[0]
        broadcast_id = None
        try:
            court_number = int(court)
        except (TypeError, ValueError):
            court_number = None
        for doc in db.collection("scheduled_broadcasts").where("tournament_id", "==", tournament_id).stream():
            data = doc.to_dict() or {}
            if data.get("court_number") == court_number or str(data.get("court_number")) == str(court):
                broadcast_id = data.get("broadcast_id")   # == the YouTube video id
        self._mapping[key] = (broadcast_id, time.time())
        return broadcast_id

    # ── broadcast details (YouTube, until known) ────────────────────────
    def _refresh_broadcast(self, db, clock: _BroadcastClock):
        if not clock.loaded:
            doc = db.collection("youtube_sync").document(clock.broadcast_id).get()
            data = doc.to_dict() if doc.exists else {}
            clock.gaps = [[g.get("from"), g.get("to")] for g in (data or {}).get("gaps", []) if g.get("from") and g.get("to")]
            clock.down_since = (data or {}).get("downSince")
            clock.merge_sessions((data or {}).get("sessions") or [])
            clock.loaded = True
        if clock.started_at is not None and clock.stream_id is not None:
            return
        timing = self._youtube(db).get_broadcast_timing(clock.broadcast_id)
        if not timing:
            raise HTTPException(status_code=404, detail=f"YouTube broadcast {clock.broadcast_id} not found.")
        started = _parse_iso(timing.get("actualStartTime"))
        # When the first frame of the recording was filmed (see SYNC_LATENCY_SECONDS).
        clock.started_at = started - SYNC_LATENCY_SECONDS if started is not None else None
        clock.ended_at = _parse_iso(timing.get("actualEndTime"))
        clock.stream_id = timing.get("boundStreamId")

    def _persist(self, db, clock: _BroadcastClock):
        db.collection("youtube_sync").document(clock.broadcast_id).set({
            "broadcastId": clock.broadcast_id,
            "actualStartTime": _iso(clock.started_at),
            "gaps": [{"from": a, "to": b} for a, b in clock.gaps],
            "downSince": clock.down_since,
            "lostSeconds": round(clock.lost_before(time.time()), 1),
            "sessions": [{"id": sid, **s} for sid, s in list(clock.sessions.items())],
            "updatedAt": datetime.now(timezone.utc).isoformat(),
        })

    # ── outage monitor: ONE liveStreams.list call for every watched court ──
    def _poll_once(self, db):
        now = time.time()
        watched = [c for c in self._clocks.values()
                   if c.stream_id and c.started_at and c.ended_at is None and now - c.last_asked < SYNC_WATCH_SECONDS]
        if not watched:
            return False
        by_stream = {}
        for c in watched:
            by_stream.setdefault(c.stream_id, []).append(c)
        ids = list(by_stream)
        for i in range(0, len(ids), 50):
            statuses = self._youtube(db).get_stream_statuses(ids[i:i + 50])
            for sid in ids[i:i + 50]:
                for c in by_stream[sid]:
                    self._apply_status(db, c, statuses.get(sid, "missing"), now)
        return True

    def _apply_status(self, db, clock: _BroadcastClock, status: Optional[str], now: float):
        clock.stream_status = status
        receiving = status == "active"
        if not receiving and clock.down_since is None:
            clock.down_since = now
            self._persist(db, clock)
        elif receiving and clock.down_since is not None:
            clock.gaps.append([clock.down_since, now])
            clock.down_since = None
            self._persist(db, clock)

    async def _monitor_loop(self, db):
        while True:
            try:
                active = await asyncio.to_thread(self._poll_once, db)
            except Exception as exc:
                print(f"[stream-position] monitor poll failed: {exc}")
                active = True
            if not active:
                self._monitor = None
                return
            await asyncio.sleep(SYNC_POLL_SECONDS)

    def _ensure_monitor(self, db):
        if self._monitor is None or self._monitor.done():
            self._monitor = asyncio.create_task(self._monitor_loop(db))

    # ── the requests ────────────────────────────────────────────────────
    async def _clock(self, db, tournament_id: str, court: str, now: float) -> _BroadcastClock:
        async with self._lock:
            broadcast_id = await asyncio.to_thread(self._broadcast_for, db, tournament_id, court)
            if not broadcast_id:
                raise HTTPException(status_code=404, detail=f"No YouTube broadcast scheduled for court {court}.")
            clock = self._clocks.get(broadcast_id) or self._clocks.setdefault(broadcast_id, _BroadcastClock(broadcast_id))
            clock.last_asked = now
            await asyncio.to_thread(self._refresh_broadcast, db, clock)
            if clock.started_at is not None and clock.ended_at is None:
                self._ensure_monitor(db)
        return clock

    def _result(self, clock: _BroadcastClock, now: float, t: float, snapshot, lead: Optional[float]) -> dict:
        wall = clock.position_at(t)
        encoder = clock.encoder_position_at(t, snapshot) if snapshot else None
        pos = encoder if encoder is not None else wall
        result = {
            "videoId": clock.broadcast_id,
            "live": clock.started_at is not None and clock.ended_at is None,
            "streamStatus": clock.stream_status,
            "down": clock.down_since is not None and clock.down_since <= t,
            "lostSeconds": round(clock.lost_before(t), 1),
            "actualStartTime": _iso(clock.started_at),
            "serverTime": _iso(now),
            "at": _iso(t),
            "method": "encoder" if encoder is not None else "wall",
        }
        if encoder is not None and wall is not None:
            result["drift"] = round(encoder - wall, 1)
            if abs(result["drift"]) > SYNC_DRIFT_WARN:
                print(f"[stream-position] {clock.broadcast_id}: encoder {encoder:.1f}s vs wall {wall:.1f}s "
                      f"(drift {result['drift']}s)")
        if pos is not None:
            seconds = max(0, int(pos - (SYNC_LEAD_SECONDS if lead is None else lead)))
            result["t"] = seconds
            result["url"] = f"https://www.youtube.com/watch?v={clock.broadcast_id}&t={seconds}s"
        return result

    async def position(self, db, tournament_id: str, court: str, at: Optional[float],
                       sessions=None, lead: Optional[float] = None) -> dict:
        now = time.time()
        clock = await self._clock(db, tournament_id, court, now)
        if sessions and clock.merge_sessions(sessions):
            await asyncio.to_thread(self._persist, db, clock)
        return self._result(clock, now, at if at is not None else now, sessions, lead)

    async def sync(self, db, tournament_id: str, court: str, at: Optional[float], sessions) -> dict:
        """Stream Clock ping: store the court's OBS sessions (always
        persisted — one write per court every few minutes) and answer with
        where the video is now, as a check."""
        now = time.time()
        clock = await self._clock(db, tournament_id, court, now)
        clock.merge_sessions(sessions)
        await asyncio.to_thread(self._persist, db, clock)
        return self._result(clock, now, at if at is not None else now, sessions, None)


stream_positions = StreamPositionService()


class StreamSession(BaseModel):
    """One OBS streaming session as the court's Stream Clock saw it."""
    id: str
    start: float          # epoch seconds (court clock)
    duration: float       # seconds of video OBS output in it
    ended: bool = False


class StreamPositionRequest(BaseModel):
    tournamentId: str
    courtId: str
    # Optional ISO time to compute the position for (a device that couldn't
    # reach the server re-asks later with the time the performance started).
    at: Optional[str] = None
    # OBS sessions as they were at that moment (Stream Clock) — enables the
    # encoder clock. Absent = wall clock only.
    sessions: Optional[List[StreamSession]] = None
    # Seconds earlier than the moment the link starts (default
    # YOUTUBE_SYNC_LEAD_SECONDS).
    leadSeconds: Optional[float] = None


class StreamSyncRequest(BaseModel):
    tournamentId: str
    courtId: str
    at: Optional[str] = None
    event: Optional[str] = None     # heartbeat / start / stop / reconnected / shutdown / manual
    sessions: List[StreamSession] = []


def _check_internal_secret(value: Optional[str]) -> None:
    secret = os.getenv("INTERNAL_SECRET")
    if not secret or value != secret:
        raise HTTPException(status_code=401, detail="Invalid internal secret.")


@router.post("/api/youtube/stream-position", tags=["YouTube"])
async def youtube_stream_position(
    payload: StreamPositionRequest,
    x_internal_secret: Optional[str] = Header(None),
    db=Depends(_db),
):
    _check_internal_secret(x_internal_secret)
    at = _parse_iso(payload.at) if payload.at else None
    return await stream_positions.position(
        db, payload.tournamentId, payload.courtId, at, payload.sessions, payload.leadSeconds)


@router.post("/api/youtube/stream-sync", tags=["YouTube"])
async def youtube_stream_sync(
    payload: StreamSyncRequest,
    x_internal_secret: Optional[str] = Header(None),
    db=Depends(_db),
):
    _check_internal_secret(x_internal_secret)
    at = _parse_iso(payload.at) if payload.at else None
    return await stream_positions.sync(db, payload.tournamentId, payload.courtId, at, payload.sessions)