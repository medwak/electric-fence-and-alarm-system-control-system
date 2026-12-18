from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from .auth import Auth, AuthError, User
from .config import Config
from .eventlog import EventLog
from .hal import HAL
from .models import Event, K, Mode, Severity, State, ZoneStatus


class StateError(Exception):
    pass


@dataclass
class _ZoneRT:
    status: ZoneStatus = ZoneStatus.OFF
    energized: bool = False
    last_v: float = 0.0
    last_seq: Optional[int] = None
    last_pulse_t: Optional[float] = None
    enabled_at: float = 0.0
    low_n: int = 0
    breach_n: int = 0
    good_n: int = 0
    breach_alarmed: bool = False


class Controller:
    """Fence monitoring + alarm state machine. Call tick() about 20 times a second."""

    def __init__(self, cfg: Config, hal: HAL, log: EventLog, auth: Auth, notifier=None,
                 clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time):
        self.cfg, self.s = cfg, cfg.settings
        self.hal, self.log, self.auth, self.notifier = hal, log, auth, notifier
        self.clock, self.wall = clock, wall
        self.lock = threading.RLock()
        self.zones = {z.id: z for z in cfg.zones}
        self.sensors = {s.id: s for s in cfg.sensors}
        self.state = State.DISARMED
        self.mode = Mode.AWAY
        self.alarm_reason: Optional[str] = None
        self.mains = True
        self.battery_low = False
        self.battery_v = 0.0
        self.fence_enabled = {z: True for z in self.zones}
        self._zs = {z: _ZoneRT() for z in self.zones}
        self._maint_until: dict = {}
        self._bypass = {s.id for s in cfg.sensors if s.bypassed}
        self._temp_bypass: set = set()
        self._prev_trig: set = set()
        self._deadline: Optional[float] = None
        self._entry_sensor: Optional[str] = None
        self._alarm_start = 0.0
        self._siren_on = False

    # ------------------------------------------------------------------ helpers
    def _emit(self, kind: str, sev: Severity = Severity.INFO, zone: Optional[str] = None,
              detail: str = "") -> None:
        ev = Event(self.wall(), kind, sev, zone, detail)
        self.log.add(ev)
        if self.notifier:
            self.notifier.notify(ev)

    def _auth(self, pin: str, role: Optional[str] = None) -> User:
        try:
            user = self.auth.verify(pin)
        except AuthError as e:
            self._emit(K.AUTH_LOCKOUT, Severity.WARNING, detail=str(e))
            raise
        if user is None:
            self._emit(K.AUTH_FAIL, Severity.WARNING, detail="wrong PIN")
            raise AuthError("invalid PIN")
        if role and user.role != role:
            raise AuthError("insufficient privileges")
        return user

    def _blocking(self, trig: set, mode: Mode, include_24h: bool) -> list:
        out = []
        for sid in sorted(trig):
            t = self.sensors[sid].type
            if t == "perimeter" or (t == "interior" and mode == Mode.AWAY):
                out.append(sid)
            elif include_24h and t in ("tamper", "panic"):
                out.append(sid)
        return out

    # ------------------------------------------------------------------ commands
    def arm(self, pin: str, mode: Mode = Mode.AWAY, force: bool = False) -> None:
        with self.lock:
            user = self._auth(pin)
            if self.state != State.DISARMED:
                raise StateError(f"cannot arm while {self.state.value}")
            bad = self._blocking(self._prev_trig, mode, include_24h=True)
            if bad and not force:
                self._emit(K.ARM_FAILED, Severity.WARNING, detail="not ready: " + ", ".join(bad))
                raise StateError("not ready, open: " + ", ".join(bad))
            self._temp_bypass = set(bad)
            self.mode = mode
            now = self.clock()
            self._emit(K.ARMING, detail=f"{mode.value} by {user.name}"
                       + (f" (forced, bypassed {', '.join(bad)})" if bad else ""))
            if self.s.exit_delay_s <= 0:
                self.state = State.EXIT_DELAY
                self._finish_exit(now, self._prev_trig)
            else:
                self.state = State.EXIT_DELAY
                self._deadline = now + self.s.exit_delay_s

    def disarm(self, pin: str) -> None:
        with self.lock:
            user = self._auth(pin)
            if self.state == State.ALARM:
                self._silence()
                self._emit(K.ALARM_CLEARED, detail=f"by {user.name}")
            if self.state != State.DISARMED:
                self._emit(K.DISARMED, detail=f"by {user.name}")
            self.state = State.DISARMED
            self._deadline = None
            self._entry_sensor = None
            self._temp_bypass.clear()
            self.alarm_reason = None

    def panic(self) -> None:
        """Panic needs no PIN (it is a 24h function)."""
        with self.lock:
            self._trigger_alarm("panic (command)", self.clock())

    def fence_set(self, pin: str, zone: Optional[str], enabled: bool,
                  minutes: Optional[float] = None) -> None:
        with self.lock:
            user = self._auth(pin)
            ids = list(self.zones) if zone in (None, "all") else [zone]
            for z in ids:
                if z not in self.zones:
                    raise ValueError(f"unknown zone {z}")
            if minutes is not None and minutes <= 0:
                raise ValueError("minutes must be positive")
            now = self.clock()
            for z in ids:
                self.fence_enabled[z] = enabled
                if enabled:
                    self._maint_until.pop(z, None)
                    self._emit(K.FENCE_ON, zone=z, detail=f"by {user.name}")
                else:
                    m = min(minutes or self.s.maintenance_max_min, self.s.maintenance_max_min)
                    self._maint_until[z] = now + m * 60
                    self._emit(K.FENCE_OFF, Severity.WARNING, zone=z,
                               detail=f"by {user.name} for {m:g} min")

    def bypass(self, pin: str, sensor: str, on: bool) -> None:
        with self.lock:
            user = self._auth(pin)
            if sensor not in self.sensors:
                raise ValueError(f"unknown sensor {sensor}")
            if self.sensors[sensor].type in ("tamper", "panic"):
                raise ValueError("tamper and panic sensors cannot be bypassed")
            (self._bypass.add if on else self._bypass.discard)(sensor)
            self._emit(K.BYPASS, Severity.WARNING if on else Severity.INFO, detail=
                       f"{sensor} {'bypassed' if on else 'restored'} by {user.name}")

    # ------------------------------------------------------------------ alarm logic
    def _trigger_alarm(self, reason: str, now: float, zone: Optional[str] = None) -> None:
        if self.state == State.ALARM:
            self._emit(K.ALARM_EXTRA, zone=zone, detail=reason)
            return
        self.state = State.ALARM
        self._deadline = None
        self.alarm_reason = reason
        self._alarm_start = now
        self._siren_on = True
        self.hal.set_siren(True)
        self.hal.set_strobe(True)
        self._emit(K.ALARM, Severity.ALARM, zone=zone, detail=reason)

    def _silence(self) -> None:
        self._siren_on = False
        self.hal.set_siren(False)
        self.hal.set_strobe(False)

    def _start_entry(self, now: float, sid: str) -> None:
        if self.s.entry_delay_s <= 0:
            self._trigger_alarm(f"door {sid}", now)
            return
        self.state = State.ENTRY_DELAY
        self._entry_sensor = sid
        self._deadline = now + self.s.entry_delay_s
        self._emit(K.ENTRY_DELAY, detail=sid)

    def _finish_exit(self, now: float, trig: set) -> None:
        bad = self._blocking(trig - self._temp_bypass, self.mode, include_24h=False)
        if bad:
            self.state = State.DISARMED
            self._deadline = None
            self._temp_bypass.clear()
            self._emit(K.ARM_FAILED, Severity.WARNING, detail="open at end of exit delay: " + ", ".join(bad))
            return
        self.state = State.ARMED
        self._deadline = None
        self._emit(K.ARMED, detail=self.mode.value)
        doors = sorted(s for s in trig - self._temp_bypass if self.sensors[s].type == "door")
        if doors:
            self._start_entry(now, doors[0])

    def _handle_new_triggers(self, new: set, now: float) -> None:
        for sid in sorted(new):
            t = self.sensors[sid].type
            if t in ("tamper", "panic"):
                self._trigger_alarm(f"{t} {sid}", now)
            elif self.state == State.ARMED:
                if t == "perimeter" or (t == "interior" and self.mode == Mode.AWAY):
                    self._trigger_alarm(f"{t} {sid}", now)
                elif t == "door":
                    self._start_entry(now, sid)
            elif self.state == State.ENTRY_DELAY and t == "perimeter":
                self._trigger_alarm(f"{t} {sid}", now)

    def _advance_state(self, now: float, trig: set) -> None:
        if self.state == State.EXIT_DELAY and self._deadline is not None and now >= self._deadline:
            self._finish_exit(now, trig)
        elif self.state == State.ENTRY_DELAY and self._deadline is not None and now >= self._deadline:
            self._trigger_alarm(f"entry delay expired ({self._entry_sensor})", now)
        elif self.state == State.ALARM and self._siren_on and \
                now - self._alarm_start >= self.s.siren_max_s:
            self._siren_on = False
            self.hal.set_siren(False)   # strobe stays on until someone disarms
            self._emit(K.SIREN_TIMEOUT, Severity.WARNING)

    # ------------------------------------------------------------------ power
    def _check_power(self) -> None:
        ok = self.hal.mains_ok()
        if ok != self.mains:
            self.mains = ok
            if ok:
                self._emit(K.MAINS_OK)
            else:
                self._emit(K.MAINS_FAIL, Severity.WARNING, detail="running on battery")
        v = self.hal.battery_volts()
        self.battery_v = v
        if not self.battery_low and v < self.s.battery_low_v:
            self.battery_low = True
            self._emit(K.BATTERY_LOW, Severity.WARNING, detail=f"{v:.2f} V")
        elif self.battery_low and v > self.s.battery_ok_v:
            self.battery_low = False
            self._emit(K.BATTERY_OK, detail=f"{v:.2f} V")

    # ------------------------------------------------------------------ fence
    def _update_fence(self, now: float, raw_trig: set) -> None:
        for zid, z in self.zones.items():
            rt = self._zs[zid]
            until = self._maint_until.get(zid)
            if until is not None and now >= until:
                self._maint_until.pop(zid)
                self.fence_enabled[zid] = True
                self._emit(K.FENCE_ON, zone=zid, detail="maintenance time ended")
            interlocked = bool(z.interlock_sensor and z.interlock_sensor in raw_trig)
            want = self.fence_enabled[zid] and not interlocked

            if want and not rt.energized:
                self.hal.set_energizer(zid, True)
                rt.energized, rt.enabled_at = True, now
                rt.status = ZoneStatus.STARTING
                rt.low_n = rt.breach_n = rt.good_n = 0
                rt.last_pulse_t = None
                rt.last_seq, _ = self.hal.fence_pulse(zid)
            elif not want and rt.energized:
                self.hal.set_energizer(zid, False)
                rt.energized = False
                rt.breach_alarmed = False
                if interlocked and self.fence_enabled[zid]:
                    rt.status = ZoneStatus.INTERLOCK
                    self._emit(K.FENCE_INTERLOCK, zone=zid, detail=f"{z.interlock_sensor} open")
                else:
                    rt.status = ZoneStatus.OFF
            elif not want and not rt.energized:
                rt.status = ZoneStatus.INTERLOCK if interlocked and self.fence_enabled[zid] \
                    else ZoneStatus.OFF
            if not rt.energized:
                continue

            seq, peak = self.hal.fence_pulse(zid)
            if seq != rt.last_seq:
                rt.last_seq, rt.last_pulse_t, rt.last_v = seq, now, peak
                self._eval_pulse(zid, rt, peak, now)
            else:
                grace = self.s.startup_grace_s if rt.last_pulse_t is None else 0.0
                ref = rt.enabled_at if rt.last_pulse_t is None else rt.last_pulse_t
                if now - ref > self.s.no_pulse_timeout_s + grace and rt.status != ZoneStatus.NO_PULSE:
                    rt.status = ZoneStatus.NO_PULSE
                    rt.last_v = 0.0
                    self._emit(K.ENERGIZER_FAIL, Severity.WARNING, zone=zid, detail="no pulses")

    def _eval_pulse(self, zid: str, rt: _ZoneRT, peak: float, now: float) -> None:
        z = self.zones[zid]
        n = z.debounce_pulses
        if peak < z.alarm_v:
            rt.breach_n += 1
            rt.low_n += 1
            rt.good_n = 0
        elif peak < z.warn_v:
            rt.breach_n = 0
            rt.low_n += 1
            rt.good_n = 0
        else:
            rt.breach_n = rt.low_n = 0
            rt.good_n += 1

        prev = rt.status
        if rt.breach_n >= n:
            new = ZoneStatus.BREACH
        elif rt.low_n >= n:
            new = ZoneStatus.LOW if prev != ZoneStatus.BREACH else ZoneStatus.BREACH
        elif peak >= z.warn_v:
            faulted = prev in (ZoneStatus.LOW, ZoneStatus.BREACH)
            new = ZoneStatus.OK if (not faulted or rt.good_n >= self.s.recover_pulses) else prev
        else:
            new = prev if prev in (ZoneStatus.OK, ZoneStatus.LOW, ZoneStatus.BREACH) else ZoneStatus.OK
        if new == prev:
            return
        rt.status = new
        if new == ZoneStatus.BREACH:
            self._emit(K.FENCE_BREACH, Severity.ALARM, zone=zid, detail=f"{peak:.0f} V")
            if not rt.breach_alarmed:
                rt.breach_alarmed = True
                if self.s.fence_24h or self.state in (State.ARMED, State.ENTRY_DELAY, State.EXIT_DELAY):
                    self._trigger_alarm(f"fence breach {zid} ({peak:.0f} V)", now, zone=zid)
        elif new == ZoneStatus.LOW:
            self._emit(K.FENCE_LOW, Severity.WARNING, zone=zid, detail=f"{peak:.0f} V")
        elif new == ZoneStatus.OK:
            if prev in (ZoneStatus.LOW, ZoneStatus.BREACH, ZoneStatus.NO_PULSE):
                self._emit(K.FENCE_RESTORED, zone=zid, detail=f"{peak:.0f} V")
            rt.breach_alarmed = False

    # ------------------------------------------------------------------ main loop
    def tick(self) -> None:
        with self.lock:
            now = self.clock()
            raw = self.hal.read_sensors()
            raw_trig = {sid for sid, v in raw.items() if v and sid in self.sensors}
            byp = self._bypass | self._temp_bypass
            trig = {sid for sid in raw_trig if sid not in byp}
            new = trig - self._prev_trig
            for sid in sorted(new):
                self._emit(K.SENSOR, detail=sid)
            self._prev_trig = trig
            self._check_power()
            self._update_fence(now, raw_trig)
            self._handle_new_triggers(new, now)
            self._advance_state(now, trig)
            self.hal.kick_watchdog()   # only reached when the whole cycle succeeded

    def log_tick_error(self, exc: Exception) -> None:
        self._emit(K.TICK_ERROR, Severity.WARNING, detail=f"{type(exc).__name__}: {exc}")

    def status(self) -> dict:
        with self.lock:
            now = self.clock()
            return {
                "state": self.state.value,
                "mode": self.mode.value,
                "alarm_reason": self.alarm_reason,
                "seconds_left": None if self._deadline is None else max(0.0, round(self._deadline - now, 1)),
                "mains": self.mains,
                "battery_v": round(self.battery_v, 2),
                "battery_low": self.battery_low,
                "open_sensors": sorted(self._prev_trig),
                "bypassed": sorted(self._bypass | self._temp_bypass),
                "zones": {
                    zid: {"name": self.zones[zid].name, "status": rt.status.value,
                          "volts": round(rt.last_v), "enabled": self.fence_enabled[zid],
                          "maintenance_left_s": None if zid not in self._maint_until
                          else max(0, round(self._maint_until[zid] - now))}
                    for zid, rt in self._zs.items()},
            }
