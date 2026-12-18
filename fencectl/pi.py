from __future__ import annotations

import threading
import time
from typing import Dict, Tuple

from .config import Config
from .hal import HAL


class ADS1115:
    """Single-shot reads of an ADS1115 over I2C (+/-4.096 V range)."""

    def __init__(self, bus: int = 1, address: int = 0x48):
        from smbus2 import SMBus  # imported lazily so the simulator runs anywhere
        self._bus, self._addr = SMBus(bus), address

    def read_volts(self, channel: int) -> float:
        if not 0 <= channel <= 3:
            raise ValueError("ADS1115 channel must be 0-3")
        cfg = 0x8000 | ((0b100 + channel) << 12) | 0x0200 | 0x0100 | 0x0080 | 0x0003
        self._bus.write_i2c_block_data(self._addr, 0x01, [cfg >> 8, cfg & 0xFF])
        time.sleep(0.009)   # 128 SPS
        hi, lo = self._bus.read_i2c_block_data(self._addr, 0x00, 2)
        raw = (hi << 8) | lo
        if raw & 0x8000:
            raw -= 0x10000
        return max(0.0, raw * 4.096 / 32768.0)

    def close(self) -> None:
        self._bus.close()


class PiHAL(HAL):
    """Raspberry Pi driver (gpiozero + ADS1115). Written to the wiring in README.md.

    Never connect the fence wire to the Pi. Fence voltage must come through a certified
    isolated HV divider / peak-hold circuit that outputs 0-3.3 V.
    """

    def __init__(self, cfg: Config):
        from gpiozero import DigitalInputDevice, DigitalOutputDevice
        hw = cfg.hardware
        self.cfg = cfg
        low = hw.get("relay_active_low", True)

        def out(pin):
            return DigitalOutputDevice(pin, active_high=not low, initial_value=False)

        self._siren = out(hw["siren_pin"])
        self._strobe = out(hw["strobe_pin"])
        self._wd = DigitalOutputDevice(hw["watchdog_pin"], initial_value=False)
        self._mains = DigitalInputDevice(hw["mains_pin"], pull_up=False)
        self._mains_ok_high = hw.get("mains_ok_high", True)

        adc = hw.get("adc", {})
        self._adc = ADS1115(adc.get("bus", 1), adc.get("address", 0x48))
        self._fence_scale = adc.get("fence_scale", 3000.0)       # fence volts per ADC volt
        self._batt_ch = adc.get("battery_channel", 3)
        self._batt_scale = adc.get("battery_scale", 5.0)         # battery volts per ADC volt

        self._energizer, self._pulse_in, self._reset = {}, {}, {}
        self._seq = {z.id: 0 for z in cfg.zones}
        self._read_seq = {z.id: 0 for z in cfg.zones}
        self._peak = {z.id: 0.0 for z in cfg.zones}
        self._plock = threading.Lock()
        for z in cfg.zones:
            self._energizer[z.id] = out(z.energizer_pin)
            dev = DigitalInputDevice(z.pulse_pin, pull_up=False, bounce_time=0.2)
            dev.when_activated = self._make_pulse_cb(z.id)
            self._pulse_in[z.id] = dev
            if z.peak_reset_pin is not None:
                self._reset[z.id] = DigitalOutputDevice(z.peak_reset_pin, initial_value=False)

        # Loops wired to ground when healthy: pull-up, active (low) = closed.
        self._sensor_dev, self._first_seen = {}, {}
        for s in cfg.sensors:
            self._sensor_dev[s.id] = DigitalInputDevice(s.pin, pull_up=True)
        self._debounce_s = hw.get("sensor_debounce_ms", 100) / 1000.0

    def _make_pulse_cb(self, zid: str):
        def cb():
            with self._plock:
                self._seq[zid] += 1
        return cb

    # --- HAL
    def read_sensors(self) -> Dict[str, bool]:
        out, now = {}, time.monotonic()
        for s in self.cfg.sensors:
            closed = self._sensor_dev[s.id].is_active          # low = shorted to ground
            raw = (not closed) if s.normally_closed else closed
            if raw:   # a cut or open loop reads as triggered: fail-safe
                t0 = self._first_seen.setdefault(s.id, now)
                out[s.id] = (now - t0) >= self._debounce_s
            else:
                self._first_seen.pop(s.id, None)
                out[s.id] = False
        return out

    def fence_pulse(self, zone_id: str) -> Tuple[int, float]:
        with self._plock:
            seq = self._seq[zone_id]
        if seq != self._read_seq[zone_id]:
            time.sleep(0.01)   # let the peak-hold settle
            ch = next(z.adc_channel for z in self.cfg.zones if z.id == zone_id)
            self._peak[zone_id] = self._adc.read_volts(ch) * self._fence_scale
            self._read_seq[zone_id] = seq
            rst = self._reset.get(zone_id)
            if rst is not None:   # discharge the peak-hold capacitor for the next pulse
                rst.on()
                time.sleep(0.005)
                rst.off()
        return self._read_seq[zone_id], self._peak[zone_id]

    def set_energizer(self, zone_id: str, on: bool) -> None:
        (self._energizer[zone_id].on if on else self._energizer[zone_id].off)()

    def set_siren(self, on: bool) -> None:
        (self._siren.on if on else self._siren.off)()

    def set_strobe(self, on: bool) -> None:
        (self._strobe.on if on else self._strobe.off)()

    def mains_ok(self) -> bool:
        return self._mains.is_active == self._mains_ok_high

    def battery_volts(self) -> float:
        return self._adc.read_volts(self._batt_ch) * self._batt_scale

    def kick_watchdog(self) -> None:
        self._wd.toggle()

    def close(self) -> None:
        for dev in (list(self._energizer.values()) + [self._siren, self._strobe, self._wd]
                    + list(self._pulse_in.values()) + list(self._sensor_dev.values())
                    + list(self._reset.values()) + [self._mains]):
            try:
                dev.close()
            except Exception:
                pass
        self._adc.close()
