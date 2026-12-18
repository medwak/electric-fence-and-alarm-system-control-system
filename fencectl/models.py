from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Optional


class State(str, Enum):
    DISARMED = "DISARMED"
    EXIT_DELAY = "EXIT_DELAY"
    ARMED = "ARMED"
    ENTRY_DELAY = "ENTRY_DELAY"
    ALARM = "ALARM"


class Mode(str, Enum):
    AWAY = "AWAY"   # all sensors active
    STAY = "STAY"   # interior sensors ignored


class ZoneStatus(str, Enum):
    OFF = "OFF"                # energizer switched off by an operator
    INTERLOCK = "INTERLOCK"    # off because the gate interlock sensor is open
    STARTING = "STARTING"      # energized, waiting for the first good pulse
    OK = "OK"
    LOW = "LOW"                # voltage below warning level (vegetation, wet fence)
    BREACH = "BREACH"          # voltage collapsed (cut, short, climbing, touch)
    NO_PULSE = "NO_PULSE"      # energizer not producing pulses


class Severity(IntEnum):
    INFO = 0
    WARNING = 1
    ALARM = 2


class K:
    """Event kinds."""
    SENSOR = "sensor_open"
    ARMING = "arming"
    ARMED = "armed"
    ARM_FAILED = "arm_failed"
    DISARMED = "disarmed"
    ENTRY_DELAY = "entry_delay"
    ALARM = "alarm"
    ALARM_EXTRA = "alarm_extra"
    ALARM_CLEARED = "alarm_cleared"
    SIREN_TIMEOUT = "siren_timeout"
    FENCE_BREACH = "fence_breach"
    FENCE_LOW = "fence_low"
    FENCE_RESTORED = "fence_restored"
    FENCE_ON = "fence_on"
    FENCE_OFF = "fence_off"
    FENCE_INTERLOCK = "fence_interlock"
    ENERGIZER_FAIL = "energizer_fail"
    MAINS_FAIL = "mains_fail"
    MAINS_OK = "mains_restored"
    BATTERY_LOW = "battery_low"
    BATTERY_OK = "battery_ok"
    BYPASS = "bypass"
    AUTH_FAIL = "auth_fail"
    AUTH_LOCKOUT = "auth_lockout"
    TICK_ERROR = "tick_error"


@dataclass
class Event:
    ts: float
    kind: str
    severity: Severity
    zone: Optional[str] = None
    detail: str = ""
