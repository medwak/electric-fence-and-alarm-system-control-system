from __future__ import annotations

import json
from dataclasses import dataclass, field, fields
from typing import Optional

SENSOR_TYPES = {"door", "perimeter", "interior", "tamper", "panic"}


class ConfigError(Exception):
    pass


@dataclass
class Settings:
    exit_delay_s: float = 30.0
    entry_delay_s: float = 20.0
    siren_max_s: float = 300.0          # siren cut-off (many municipalities cap this)
    no_pulse_timeout_s: float = 4.0     # no energizer pulse for this long => fault
    startup_grace_s: float = 6.0        # extra wait for the first pulse after switching on
    recover_pulses: int = 3             # good pulses needed to clear LOW/BREACH
    fence_24h: bool = True              # fence breach alarms even when disarmed
    maintenance_max_min: float = 60.0   # fence-off is always timed, never permanent
    battery_low_v: float = 11.8
    battery_ok_v: float = 12.4
    tick_s: float = 0.05
    notify_min_interval_s: float = 60.0
    lockout_attempts: int = 5
    lockout_s: float = 300.0


@dataclass
class ZoneConfig:
    id: str
    name: str = ""
    nominal_v: float = 8000.0
    warn_v: float = 5000.0
    alarm_v: float = 2000.0
    debounce_pulses: int = 2
    interlock_sensor: Optional[str] = None   # energizer is cut while this sensor is open (gate)
    energizer_pin: Optional[int] = None
    pulse_pin: Optional[int] = None
    adc_channel: int = 0
    peak_reset_pin: Optional[int] = None


@dataclass
class SensorConfig:
    id: str
    type: str
    name: str = ""
    pin: Optional[int] = None
    normally_closed: bool = True
    bypassed: bool = False


@dataclass
class Config:
    settings: Settings = field(default_factory=Settings)
    zones: list = field(default_factory=list)
    sensors: list = field(default_factory=list)
    hardware: dict = field(default_factory=dict)
    notify: dict = field(default_factory=dict)
    api: dict = field(default_factory=dict)
    paths: dict = field(default_factory=lambda: {"users": "users.json", "db": "events.db"})

    @staticmethod
    def _build(cls, data: dict, what: str):
        allowed = {f.name for f in fields(cls)}
        extra = set(data) - allowed
        if extra:
            raise ConfigError(f"unknown {what} keys: {sorted(extra)}")
        try:
            return cls(**data)
        except TypeError as e:
            raise ConfigError(f"bad {what}: {e}") from e

    @classmethod
    def from_dict(cls, d: dict) -> "Config":
        cfg = cls(
            settings=cls._build(Settings, d.get("settings", {}), "settings"),
            zones=[cls._build(ZoneConfig, z, "zone") for z in d.get("zones", [])],
            sensors=[cls._build(SensorConfig, s, "sensor") for s in d.get("sensors", [])],
            hardware=d.get("hardware", {}),
            notify=d.get("notify", {}),
            api=d.get("api", {}),
        )
        if "paths" in d:
            cfg.paths = {**cfg.paths, **d["paths"]}
        cfg.validate()
        return cfg

    @classmethod
    def load(cls, path: str) -> "Config":
        with open(path, encoding="utf-8") as f:
            return cls.from_dict(json.load(f))

    def validate(self) -> None:
        zids = [z.id for z in self.zones]
        sids = [s.id for s in self.sensors]
        if len(set(zids)) != len(zids):
            raise ConfigError("duplicate zone ids")
        if len(set(sids)) != len(sids):
            raise ConfigError("duplicate sensor ids")
        for s in self.sensors:
            if s.type not in SENSOR_TYPES:
                raise ConfigError(f"sensor {s.id}: type must be one of {sorted(SENSOR_TYPES)}")
            if s.type in ("tamper", "panic") and s.bypassed:
                raise ConfigError(f"sensor {s.id}: {s.type} sensors cannot be bypassed")
        for z in self.zones:
            if not (0 < z.alarm_v < z.warn_v < z.nominal_v):
                raise ConfigError(f"zone {z.id}: need 0 < alarm_v < warn_v < nominal_v")
            if z.debounce_pulses < 1:
                raise ConfigError(f"zone {z.id}: debounce_pulses must be >= 1")
            if z.interlock_sensor and z.interlock_sensor not in sids:
                raise ConfigError(f"zone {z.id}: unknown interlock sensor {z.interlock_sensor}")
        st = self.settings
        if st.battery_low_v >= st.battery_ok_v:
            raise ConfigError("battery_low_v must be below battery_ok_v")
        if st.maintenance_max_min <= 0 or st.siren_max_s <= 0:
            raise ConfigError("maintenance_max_min and siren_max_s must be positive")
