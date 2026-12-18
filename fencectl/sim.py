from __future__ import annotations

import random
from typing import Callable, Dict, Tuple

from .config import Config
from .hal import HAL


class VClock:
    """Virtual clock so scenarios and tests run instantly."""

    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


FAULT_FACTOR = {"none": 1.0, "veg": 0.55, "touch": 0.15, "short": 0.02, "cut": 0.0}
FAULTS = tuple(FAULT_FACTOR) + ("dead",)


class SimHAL(HAL):
    """Simulated fence, sensors, siren and power. No hardware needed."""

    def __init__(self, cfg: Config, clock: Callable[[], float], pulse_period: float = 1.2,
                 seed: int = 1):
        self.cfg, self.clock, self.period = cfg, clock, pulse_period
        self.rng = random.Random(seed)
        self._sensors: Dict[str, bool] = {s.id: False for s in cfg.sensors}
        self._on = {z.id: False for z in cfg.zones}
        self._fault = {z.id: "none" for z in cfg.zones}
        self._seq = {z.id: 0 for z in cfg.zones}
        self._peak = {z.id: 0.0 for z in cfg.zones}
        self._next = {z.id: 0.0 for z in cfg.zones}
        self._mains = True
        self._batt = 13.6
        self._last = clock()
        self.siren = False
        self.strobe = False
        self.watchdog_kicks = 0

    # --- scenario controls (not part of the HAL interface)
    def set_sensor(self, sid: str, triggered: bool) -> None:
        if sid not in self._sensors:
            raise KeyError(sid)
        self._sensors[sid] = triggered

    def set_fault(self, zone: str, mode: str) -> None:
        if mode not in FAULTS:
            raise ValueError(f"fault must be one of {FAULTS}")
        if zone not in self._fault:
            raise KeyError(zone)
        self._fault[zone] = mode

    def set_mains(self, ok: bool) -> None:
        self._mains = ok

    def energized(self, zone: str) -> bool:
        return self._on[zone]

    # --- HAL
    def read_sensors(self) -> Dict[str, bool]:
        return dict(self._sensors)

    def fence_pulse(self, zone_id: str) -> Tuple[int, float]:
        if not self._on[zone_id]:
            return self._seq[zone_id], 0.0
        now = self.clock()
        nominal = next(z.nominal_v for z in self.cfg.zones if z.id == zone_id)
        mode = self._fault[zone_id]
        while now >= self._next[zone_id]:
            self._next[zone_id] += self.period
            if mode == "dead":
                continue
            self._seq[zone_id] += 1
            noise = 1.0 + self.rng.uniform(-0.03, 0.03)
            self._peak[zone_id] = nominal * FAULT_FACTOR[mode] * noise
        return self._seq[zone_id], self._peak[zone_id]

    def set_energizer(self, zone_id: str, on: bool) -> None:
        if on and not self._on[zone_id]:
            self._next[zone_id] = self.clock() + self.period
        self._on[zone_id] = on

    def set_siren(self, on: bool) -> None:
        self.siren = on

    def set_strobe(self, on: bool) -> None:
        self.strobe = on

    def mains_ok(self) -> bool:
        return self._mains

    def battery_volts(self) -> float:
        now = self.clock()
        dt, self._last = now - self._last, now
        if self._mains:
            self._batt = min(13.8, self._batt + 0.01 * dt)
        else:
            self._batt = max(9.0, self._batt - 0.003 * dt)   # about 0.18 V per minute
        return self._batt

    def kick_watchdog(self) -> None:
        self.watchdog_kicks += 1
