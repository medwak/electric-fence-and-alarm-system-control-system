from __future__ import annotations

import sqlite3
import threading
from typing import List

from .models import Event, Severity


class EventLog:
    def __init__(self, path: str = ":memory:"):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, "
                "severity INTEGER, zone TEXT, detail TEXT)")
            self._db.commit()

    def add(self, ev: Event) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO events (ts, kind, severity, zone, detail) VALUES (?,?,?,?,?)",
                (ev.ts, ev.kind, int(ev.severity), ev.zone, ev.detail))
            self._db.commit()

    def recent(self, n: int = 50) -> List[Event]:
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, kind, severity, zone, detail FROM events ORDER BY id DESC LIMIT ?",
                (int(n),)).fetchall()
        return [Event(r[0], r[1], Severity(r[2]), r[3], r[4]) for r in reversed(rows)]

    def close(self) -> None:
        with self._lock:
            self._db.close()
