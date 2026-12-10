from abc import ABC, abstractmethod
from datetime import datetime
from typing import List, Optional, Tuple
from domain.entities import Case, Tournament

# Position after a tournament in a dateTime-ordered list: (dateTime, id).
TournamentCursor = Tuple[datetime, str]

class TournamentPort(ABC):
    """
    An outbound port interface. The infrastructure layer 
    must implement this to talk to Firebase.
    """
    @abstractmethod
    def createTournament(self, tournament: Tournament) -> None:
        pass

    @abstractmethod
    def updateTournament(self, tournament: Tournament) -> None:
        pass

    @abstractmethod
    def getTournaments(self) -> List[Tournament]:
        pass

    @abstractmethod
    def getTournament(self, tournament_id: str) -> Optional[Tournament]:
        pass

    @abstractmethod
    def getTournamentsByStatus(
        self, status: str, isExternalPublic: Optional[bool] = None, newest_first: bool = False,
    ) -> List[Tournament]: ...

    @abstractmethod
    def getTournamentsPage(
        self, status: str, limit: int, cursor: Optional[TournamentCursor] = None,
        isExternalPublic: Optional[bool] = None, newest_first: bool = False,
    ) -> Tuple[List[Tournament], Optional[TournamentCursor]]: ...

    @abstractmethod
    def setTournamentStatus(self, tournament_id: str, status: str) -> None: ...

    @abstractmethod
    def deleteTournament(self, tournament_id: str) -> None: ...