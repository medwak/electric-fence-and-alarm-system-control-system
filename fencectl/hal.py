from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, Tuple


class HAL(ABC):
    """Hardware abstraction layer. The controller only talks to this interface."""

    @abstractmethod
    def read_sensors(self) -> Dict[str, bool]:
        """sensor id -> True when the sensor is TRIGGERED (open loop, motion, pressed).
        Polarity (normally closed / open) is handled by the driver."""

    @abstractmethod
    def fence_pulse(self, zone_id: str) -> Tuple[int, float]:
        """(pulse sequence number, peak volts of the latest pulse) as seen at the far end."""

    @abstractmethod
    def set_energizer(self, zone_id: str, on: bool) -> None: ...

    @abstractmethod
    def set_siren(self, on: bool) -> None: ...

    @abstractmethod
    def set_strobe(self, on: bool) -> None: ...

    @abstractmethod
    def mains_ok(self) -> bool: ...

    @abstractmethod
    def battery_volts(self) -> float: ...

    @abstractmethod
    def kick_watchdog(self) -> None:
        """Called once per healthy control cycle. Stops being called if the loop hangs."""

    def close(self) -> None:
        pass
