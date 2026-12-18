from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from typing import Callable, Optional


class AuthError(Exception):
    pass


@dataclass
class User:
    name: str
    role: str  # "user" or "admin"


class Auth:
    """PIN store (PBKDF2 hashed) with brute-force lockout."""

    def __init__(self, path: Optional[str] = None, attempts: int = 5, lockout_s: float = 300.0,
                 clock: Callable[[], float] = time.monotonic, iterations: int = 200_000):
        self.path = path
        self.attempts = attempts
        self.lockout_s = lockout_s
        self.clock = clock
        self.iterations = iterations
        self._users: dict = {}
        self._fails = 0
        self._locked_until = 0.0
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self._users = json.load(f)

    def _hash(self, pin: str, salt: bytes, iters: int) -> str:
        return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, iters).hex()

    def add_user(self, name: str, pin: str, role: str = "user") -> None:
        if role not in ("user", "admin"):
            raise ValueError("role must be user or admin")
        if not re.fullmatch(r"\d{4,8}", pin):
            raise ValueError("PIN must be 4 to 8 digits")
        if not name:
            raise ValueError("name required")
        salt = secrets.token_bytes(16)
        self._users[name] = {"salt": salt.hex(), "iters": self.iterations,
                             "hash": self._hash(pin, salt, self.iterations), "role": role}
        self._save()

    def remove_user(self, name: str) -> None:
        self._users.pop(name, None)
        self._save()

    def names(self) -> list:
        return sorted((n, u["role"]) for n, u in self._users.items())

    def _save(self) -> None:
        if not self.path:
            return
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self._users, f, indent=2)
        os.replace(tmp, self.path)

    def verify(self, pin: str) -> Optional[User]:
        """Return the matching user, None for a wrong PIN, raise AuthError while locked out."""
        now = self.clock()
        if now < self._locked_until:
            raise AuthError(f"locked out for {self._locked_until - now:.0f}s")
        pin = str(pin or "")
        found = None
        for name, u in self._users.items():  # check every user: constant work per attempt
            h = self._hash(pin, bytes.fromhex(u["salt"]), u["iters"])
            if hmac.compare_digest(h, u["hash"]) and found is None:
                found = User(name, u["role"])
        if found:
            self._fails = 0
            return found
        self._fails += 1
        if self._fails >= self.attempts:
            self._locked_until = now + self.lockout_s
            self._fails = 0
        return None
