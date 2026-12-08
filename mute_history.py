import sqlite3
from threading import RLock
from pathlib import Path


class MuteHistory:
    def __init__(self, path: Path):
        self.path = path
        self._lock = RLock()
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        with self._connection:
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS mute_events ("
                "session TEXT NOT NULL, user_id TEXT NOT NULL, timestamp REAL NOT NULL)"
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS mute_events_lookup "
                "ON mute_events (session, user_id, timestamp)"
            )
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS mute_leave_cleanups ("
                "session TEXT NOT NULL, user_id TEXT NOT NULL, delete_after REAL NOT NULL, "
                "PRIMARY KEY (session, user_id))"
            )

    def cancel_leave_cleanup(self, session, user_id):
        with self._lock, self._connection:
            self._connection.execute('DELETE FROM mute_leave_cleanups WHERE session=? AND user_id=?', (session, user_id))

    def count(self, session: str, user_id: str, since: float = 0) -> int:
        with self._lock:
            return self._connection.execute(
                "SELECT COUNT(*) FROM mute_events WHERE session = ? AND user_id = ? AND timestamp >= ?",
                (session, user_id, since),
            ).fetchone()[0]

    def record(self, session: str, user_id: str, timestamp: float) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO mute_events (session, user_id, timestamp) VALUES (?, ?, ?)",
                (session, user_id, timestamp),
            )

    def clear(self, session: str, user_id: str) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "DELETE FROM mute_events WHERE session = ? AND user_id = ?",
                (session, user_id),
            )

    def schedule_leave_cleanup(self, session: str, user_id: str, delete_after: float) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO mute_leave_cleanups (session, user_id, delete_after) "
                "VALUES (?, ?, ?) ON CONFLICT(session, user_id) "
                "DO UPDATE SET delete_after = excluded.delete_after",
                (session, user_id, delete_after),
            )

    def pending_leave_cleanups(self) -> list[tuple[str, str, float]]:
        with self._lock:
            return self._connection.execute(
                "SELECT session, user_id, delete_after FROM mute_leave_cleanups"
            ).fetchall()

    def cleanup_member_if_due(self, session: str, user_id: str, now: float) -> bool:
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT delete_after FROM mute_leave_cleanups "
                "WHERE session = ? AND user_id = ?",
                (session, user_id),
            ).fetchone()
            if row is None or row[0] > now:
                return False
            self._connection.execute(
                "DELETE FROM mute_events WHERE session = ? AND user_id = ?",
                (session, user_id),
            )
            self._connection.execute(
                "DELETE FROM mute_leave_cleanups WHERE session = ? AND user_id = ?",
                (session, user_id),
            )
            return True

    def close(self) -> None:
        with self._lock:
            self._connection.close()
