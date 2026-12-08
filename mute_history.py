import sqlite3
from pathlib import Path


class MuteHistory:
    def __init__(self, path: Path):
        self.path = path
        self._connection = sqlite3.connect(self.path)
        with self._connection:
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS mute_events ("
                "session TEXT NOT NULL, user_id TEXT NOT NULL, timestamp REAL NOT NULL)"
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS mute_events_lookup "
                "ON mute_events (session, user_id, timestamp)"
            )

    def count(self, session: str, user_id: str, since: float = 0) -> int:
        return self._connection.execute(
            "SELECT COUNT(*) FROM mute_events WHERE session = ? AND user_id = ? AND timestamp >= ?",
            (session, user_id, since),
        ).fetchone()[0]

    def record(self, session: str, user_id: str, timestamp: float) -> None:
        with self._connection:
            self._connection.execute(
                "INSERT INTO mute_events (session, user_id, timestamp) VALUES (?, ?, ?)",
                (session, user_id, timestamp),
            )

    def close(self) -> None:
        self._connection.close()
