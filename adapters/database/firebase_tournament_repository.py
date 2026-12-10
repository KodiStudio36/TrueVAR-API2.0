from datetime import datetime, timezone
from typing import List, Optional, Tuple
import logging

from google.cloud.firestore import Client
from domain.entities import Tournament
from domain.ports.tournament_port import TournamentCursor, TournamentPort

from firebase_admin import db as rtdb  # Realtime Database, separate from Firestore

logger = logging.getLogger(__name__)

RTDB_URL = "https://easytkd-default-rtdb.europe-west1.firebasedatabase.app/"


class FirebaseTournamentRepository(TournamentPort):
    """Concrete implementation of outbound port talking to Firebase Firestore"""

    def __init__(self, db: Client):
        self.db = db
        self.collection = self.db.collection("tournaments")

    def _delete_rtdb_tournament(self, tournament_id: str) -> None:
        """
        Best-effort cleanup of tournaments/{tournament_id} in the Realtime
        Database. RTDB is a separate product from Firestore (different URL,
        different region here — europe-west1), so it needs its own
        reference with an explicit url= rather than relying on whatever
        default database the firebase_admin app was initialized with.

        Deleting a path that doesn't exist is a harmless no-op in RTDB, so
        this is safe to call unconditionally on both delete and archive.
        Wrapped in try/except so an RTDB outage doesn't roll back or fail
        a Firestore operation that already succeeded.
        """
        try:
            rtdb.reference(f"tournaments/{tournament_id}", url=RTDB_URL).delete()
        except Exception:
            logger.exception(
                "Failed to delete RTDB tournaments/%s (Firestore side already committed)",
                tournament_id,
            )

    def createTournament(self, tournament: Tournament) -> Tournament:
        # Generates a new auto-id reference before writing
        doc_ref = self.collection.document()
        tournament.id = doc_ref.id

        # Write to Firestore
        doc_ref.set(tournament.toJson())
        return tournament

    def updateTournament(self, tournament: Tournament) -> None:
        doc_ref = self.collection.document(tournament.id)
        doc_ref.set(tournament.toJson())

    def getTournaments(self) -> List[Tournament]:
        docs = self.collection.stream()
        tournaments = []
        for doc in docs:
            data = doc.to_dict()
            tournaments.append(Tournament.fromJson(doc.id, data))
        return tournaments

    def getTournament(self, tournament_id: str) -> Optional[Tournament]:
        doc_ref = self.collection.document(tournament_id).get()
        if not doc_ref.exists:
            return None

        data = doc_ref.to_dict()
        return Tournament.fromJson(doc_ref.id, data)

    def _status_query(self, status: str, isExternalPublic: Optional[bool], newest_first: bool):
        direction = "DESCENDING" if newest_first else "ASCENDING"
        query = self.collection.where("status", "==", status)
        if isExternalPublic is not None:
            query = query.where("isExternalPublic", "==", isExternalPublic)
        # __name__ breaks ties between same-dateTime tournaments so a cursor
        # never skips or repeats one. Uses the same composite indexes as
        # ordering by dateTime alone. Docs without dateTime are left out.
        return query.order_by("dateTime", direction=direction).order_by("__name__", direction=direction)

    def getTournamentsByStatus(
        self, status: str, isExternalPublic: Optional[bool] = None, newest_first: bool = False,
    ) -> List[Tournament]:
        """Every tournament with this status in ONE streamed query — each
        doc is read once (offset paging re-billed every skipped doc)."""
        docs = self._status_query(status, isExternalPublic, newest_first).stream()
        return [Tournament.fromJson(doc.id, doc.to_dict()) for doc in docs]

    def getTournamentsPage(
        self, status: str, limit: int = 10, cursor: Optional[TournamentCursor] = None,
        isExternalPublic: Optional[bool] = None, newest_first: bool = False,
    ) -> Tuple[List[Tournament], Optional[TournamentCursor]]:
        """One page, keyset-paginated. `cursor` is the (dateTime, id) of the
        last tournament of the previous page; the returned cursor is None
        when there is nothing after this page (one extra doc is fetched to
        know that for sure)."""
        query = self._status_query(status, isExternalPublic, newest_first)
        if cursor is not None:
            query = query.start_after({"dateTime": cursor[0], "__name__": cursor[1]})
        docs = list(query.limit(limit + 1).stream())
        page, more = docs[:limit], len(docs) > limit
        next_cursor = None
        if more and page:
            last = page[-1]
            next_cursor = ((last.to_dict() or {}).get("dateTime"), last.id)
        return [Tournament.fromJson(d.id, d.to_dict()) for d in page], next_cursor

    def setTournamentStatus(self, tournament_id: str, status: str) -> None:
        self.collection.document(tournament_id).update({"status": status})
        if status == "archived":
            self._delete_rtdb_tournament(tournament_id)

    def deleteTournament(self, tournament_id: str) -> None:
        self.collection.document(tournament_id).delete()
        self._delete_rtdb_tournament(tournament_id)