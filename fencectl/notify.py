from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Callable, Iterable, List

from .models import Event, Severity

log = logging.getLogger("fencectl.notify")


class ConsoleSink:
    def send(self, text: str) -> None:
        print(f"[notify] {text}", flush=True)


class GsmModem:
    """Minimal AT-command SMS sender (SIM800/SIM900/SIM7600 and similar)."""

    def __init__(self, port: str, baud: int = 115200, pin: str = ""):
        import serial  # pyserial, imported lazily
        self._ser = serial.Serial(port, baud, timeout=2)
        self._lock = threading.Lock()
        self._cmd("AT")
        if pin:
            self._cmd(f"AT+CPIN={pin}")
        self._cmd("AT+CMGF=1")

    def _read_until(self, tokens: Iterable[bytes], timeout: float) -> bytes:
        end, buf = time.monotonic() + timeout, b""
        while time.monotonic() < end:
            buf += self._ser.read(self._ser.in_waiting or 1)
            if any(t in buf for t in tokens):
                break
        return buf

    def _cmd(self, cmd: str, timeout: float = 5.0) -> bytes:
        self._ser.write((cmd + "\r").encode())
        resp = self._read_until((b"OK", b"ERROR"), timeout)
        if b"ERROR" in resp or b"OK" not in resp:
            raise RuntimeError(f"modem rejected {cmd.split('=')[0]}")
        return resp

    def send_sms(self, number: str, text: str) -> None:
        with self._lock:
            self._ser.write(f'AT+CMGS="{number}"\r'.encode())
            if b">" not in self._read_until((b">", b"ERROR"), 5):
                raise RuntimeError("modem did not accept SMS recipient")
            self._ser.write(text.encode("ascii", "replace")[:160] + b"\x1a")
            if b"+CMGS" not in self._read_until((b"+CMGS", b"ERROR"), 30):
                raise RuntimeError("SMS send failed")


class SmsSink:
    def __init__(self, modem: GsmModem, numbers: List[str]):
        self.modem, self.numbers = modem, numbers

    def send(self, text: str) -> None:
        for n in self.numbers:
            try:
                self.modem.send_sms(n, text)
            except Exception as e:  # keep going: one bad number must not block the others
                log.error("SMS to %s failed: %s", n, e)


class Notifier:
    """Rate-limited fan-out of events to sinks. Sends in a worker thread so a slow modem
    never delays the control loop."""

    def __init__(self, sinks: list, min_interval_s: float = 60.0,
                 min_severity: Severity = Severity.WARNING,
                 clock: Callable[[], float] = time.monotonic, background: bool = True,
                 site: str = "FENCE"):
        self.sinks, self.interval, self.min_sev = sinks, min_interval_s, min_severity
        self.clock, self.site = clock, site
        self._last: dict = {}
        self._q: "queue.Queue[str]" = queue.Queue(maxsize=100)
        self._bg = background
        if background:
            threading.Thread(target=self._worker, daemon=True).start()

    def notify(self, ev: Event) -> None:
        if ev.severity < self.min_sev:
            return
        key = (ev.kind, ev.zone, ev.detail)
        now = self.clock()
        if key in self._last and now - self._last[key] < self.interval:
            return
        self._last[key] = now
        zone = f" {ev.zone}" if ev.zone else ""
        text = f"{self.site} {ev.severity.name}: {ev.kind}{zone} {ev.detail}".strip()
        if self._bg:
            try:
                self._q.put_nowait(text)
            except queue.Full:
                log.error("notification queue full, dropped: %s", text)
        else:
            self._deliver(text)

    def _deliver(self, text: str) -> None:
        for s in self.sinks:
            try:
                s.send(text)
            except Exception as e:
                log.error("notify sink failed: %s", e)

    def _worker(self) -> None:
        while True:
            self._deliver(self._q.get())
