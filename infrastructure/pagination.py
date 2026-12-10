"""Opaque cursors for keyset-paginated tournament lists.

A cursor is the (dateTime, id) of the last tournament on the previous page
(see FirebaseTournamentRepository.getTournamentsPage), sent to clients as
URL-safe base64 JSON. Clients must treat it as an opaque string.
"""
import base64
import json
from datetime import datetime
from typing import Optional

from domain.ports.tournament_port import TournamentCursor


def encode_tournament_cursor(cursor: Optional[TournamentCursor]) -> Optional[str]:
    if cursor is None:
        return None
    dt, doc_id = cursor
    raw = json.dumps({"t": dt.isoformat() if dt is not None else None, "id": doc_id})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_tournament_cursor(value: Optional[str]) -> Optional[TournamentCursor]:
    """None for an empty value; ValueError for anything malformed."""
    if not value:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode())
        doc_id = data["id"]
        if not isinstance(doc_id, str) or not doc_id or "/" in doc_id:
            raise ValueError
        dt = datetime.fromisoformat(data["t"]) if data.get("t") is not None else None
        return dt, doc_id
    except Exception as exc:
        raise ValueError("invalid cursor") from exc
