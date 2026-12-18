import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fencectl.auth import Auth, AuthError
from fencectl.config import Config, ConfigError
from fencectl.controller import Controller, StateError
from fencectl.eventlog import EventLog
from fencectl.models import K, Mode, Severity, State, ZoneStatus
from fencectl.notify import Notifier
from fencectl.sim import SimHAL, VClock

with open(os.path.join(os.path.dirname(__file__), "..", "config.example.json")) as f:
    CFG = json.load(f)


class Capture:
    def __init__(self):
        self.msgs = []

    def send(self, t):
        self.msgs.append(t)


class Base(unittest.TestCase):
    def setUp(self, cfg_dict=None):
        self.cfg = Config.from_dict(cfg_dict or CFG)
        self.vc = VClock()
        self.hal = SimHAL(self.cfg, self.vc)
        self.auth = Auth(None, attempts=3, lockout_s=60, clock=self.vc, iterations=1000)
        self.auth.add_user("owner", "1234", "admin")
        self.log = EventLog()
        self.cap = Capture()
        note = Notifier([self.cap], 60, clock=self.vc, background=False)
        self.c = Controller(self.cfg, self.hal, self.log, self.auth, note, clock=self.vc)
        self.run_for(10)   # let the fence start up

    def run_for(self, sec):
        for _ in range(int(round(sec / self.cfg.settings.tick_s))):
            self.vc.advance(self.cfg.settings.tick_s)
            self.c.tick()

    def kinds(self):
        return [e.kind for e in self.log.recent(500)]

    def arm_away(self):
        self.c.arm("1234", Mode.AWAY)
        self.run_for(self.cfg.settings.exit_delay_s + 1)
        self.assertEqual(self.c.state, State.ARMED)


class TestArming(Base):
    def test_exit_delay_then_armed(self):
        self.c.arm("1234")
        self.assertEqual(self.c.state, State.EXIT_DELAY)
        self.run_for(31)
        self.assertEqual(self.c.state, State.ARMED)

    def test_not_ready_when_window_open(self):
        self.hal.set_sensor("window", True)
        self.run_for(1)
        with self.assertRaises(StateError):
            self.c.arm("1234")
        self.assertEqual(self.c.state, State.DISARMED)

    def test_force_arm_bypasses_open_sensor(self):
        self.hal.set_sensor("window", True)
        self.run_for(1)
        self.c.arm("1234", force=True)
        self.run_for(31)
        self.assertEqual(self.c.state, State.ARMED)
        self.assertIn("window", self.c.status()["bypassed"])
        self.c.disarm("1234")
        self.assertNotIn("window", self.c.status()["bypassed"])

    def test_door_open_during_exit_is_fine(self):
        self.c.arm("1234")
        self.hal.set_sensor("front_door", True)
        self.run_for(10)
        self.hal.set_sensor("front_door", False)
        self.run_for(25)
        self.assertEqual(self.c.state, State.ARMED)

    def test_door_left_open_at_end_of_exit_starts_entry_delay(self):
        self.c.arm("1234")
        self.hal.set_sensor("front_door", True)
        self.run_for(31)
        self.assertEqual(self.c.state, State.ENTRY_DELAY)

    def test_wrong_pin_and_lockout(self):
        for _ in range(2):
            with self.assertRaises(AuthError):
                self.c.arm("0000")
        with self.assertRaises(AuthError):
            self.c.arm("0000")
        with self.assertRaises(AuthError):   # locked even with the right PIN
            self.c.arm("1234")
        self.vc.advance(61)
        self.c.arm("1234")
        self.assertEqual(self.c.state, State.EXIT_DELAY)


class TestAlarm(Base):
    def test_entry_delay_disarm_in_time(self):
        self.arm_away()
        self.hal.set_sensor("front_door", True)
        self.run_for(5)
        self.assertEqual(self.c.state, State.ENTRY_DELAY)
        self.c.disarm("1234")
        self.run_for(30)
        self.assertEqual(self.c.state, State.DISARMED)
        self.assertFalse(self.hal.siren)

    def test_entry_delay_expires(self):
        self.arm_away()
        self.hal.set_sensor("front_door", True)
        self.run_for(21)
        self.assertEqual(self.c.state, State.ALARM)
        self.assertTrue(self.hal.siren and self.hal.strobe)

    def test_perimeter_instant_alarm(self):
        self.arm_away()
        self.hal.set_sensor("window", True)
        self.run_for(0.2)
        self.assertEqual(self.c.state, State.ALARM)

    def test_interior_ignored_in_stay(self):
        self.c.arm("1234", Mode.STAY)
        self.run_for(31)
        self.hal.set_sensor("pir_hall", True)
        self.run_for(1)
        self.assertEqual(self.c.state, State.ARMED)

    def test_interior_alarms_in_away(self):
        self.arm_away()
        self.hal.set_sensor("pir_hall", True)
        self.run_for(1)
        self.assertEqual(self.c.state, State.ALARM)

    def test_tamper_alarms_when_disarmed(self):
        self.hal.set_sensor("energizer_box", True)
        self.run_for(1)
        self.assertEqual(self.c.state, State.ALARM)

    def test_panic_command(self):
        self.c.panic()
        self.assertEqual(self.c.state, State.ALARM)

    def test_siren_cuts_off_strobe_stays(self):
        self.arm_away()
        self.hal.set_sensor("window", True)
        self.run_for(301)
        self.assertEqual(self.c.state, State.ALARM)
        self.assertFalse(self.hal.siren)
        self.assertTrue(self.hal.strobe)
        self.c.disarm("1234")
        self.assertFalse(self.hal.strobe)
        self.assertEqual(self.c.state, State.DISARMED)

    def test_alarm_sends_notification(self):
        self.arm_away()
        self.hal.set_sensor("window", True)
        self.run_for(1)
        self.assertTrue(any("ALARM" in m and "window" in m for m in self.cap.msgs))


class TestFence(Base):
    def test_healthy_fence_is_ok(self):
        self.assertTrue(all(z["status"] == "OK" for z in self.c.status()["zones"].values()))

    def test_touch_breach_triggers_24h_alarm(self):
        self.hal.set_fault("Z1", "touch")
        self.run_for(5)
        self.assertEqual(self.c.state, State.ALARM)
        self.assertEqual(self.c.status()["zones"]["Z1"]["status"], "BREACH")

    def test_single_dropped_pulse_is_ignored(self):
        self.hal.set_fault("Z1", "touch")
        self.run_for(1.3)    # one pulse only
        self.hal.set_fault("Z1", "none")
        self.run_for(10)
        self.assertEqual(self.c.state, State.DISARMED)

    def test_breach_not_alarmed_when_fence_24h_off(self):
        d = json.loads(json.dumps(CFG))
        d["settings"]["fence_24h"] = False
        Base.setUp(self, d)
        self.hal.set_fault("Z1", "cut")
        self.run_for(6)
        self.assertEqual(self.c.state, State.DISARMED)
        self.assertEqual(self.c.status()["zones"]["Z1"]["status"], "BREACH")

    def test_vegetation_is_warning_not_alarm_and_recovers(self):
        self.hal.set_fault("Z1", "veg")
        self.run_for(6)
        self.assertEqual(self.c.status()["zones"]["Z1"]["status"], "LOW")
        self.assertEqual(self.c.state, State.DISARMED)
        self.hal.set_fault("Z1", "none")
        self.run_for(6)
        self.assertEqual(self.c.status()["zones"]["Z1"]["status"], "OK")
        self.assertIn(K.FENCE_RESTORED, self.kinds())

    def test_dead_energizer_flagged(self):
        self.hal.set_fault("Z1", "dead")
        self.run_for(8)
        self.assertEqual(self.c.status()["zones"]["Z1"]["status"], "NO_PULSE")
        self.assertIn(K.ENERGIZER_FAIL, self.kinds())

    def test_gate_interlock_cuts_energizer_without_alarm(self):
        self.hal.set_sensor("gate", True)
        self.run_for(1)
        self.assertFalse(self.hal.energized("Z2"))
        self.assertTrue(self.hal.energized("Z1"))
        self.assertEqual(self.c.status()["zones"]["Z2"]["status"], "INTERLOCK")
        self.hal.set_sensor("gate", False)
        self.run_for(10)
        self.assertTrue(self.hal.energized("Z2"))
        self.assertEqual(self.c.status()["zones"]["Z2"]["status"], "OK")

    def test_maintenance_off_is_timed(self):
        self.c.fence_set("1234", "Z1", False, minutes=2)
        self.run_for(1)
        self.assertFalse(self.hal.energized("Z1"))
        self.assertEqual(self.c.status()["zones"]["Z1"]["status"], "OFF")
        self.run_for(125)
        self.assertTrue(self.hal.energized("Z1"))

    def test_maintenance_capped(self):
        self.c.fence_set("1234", "Z1", False, minutes=9999)
        self.assertLessEqual(self.c.status()["zones"]["Z1"]["maintenance_left_s"], 3600)

    def test_fence_off_needs_pin(self):
        with self.assertRaises(AuthError):
            self.c.fence_set("9999", "Z1", False)
        self.assertTrue(self.hal.energized("Z1"))


class TestPower(Base):
    def test_mains_fail_and_battery_hysteresis(self):
        self.hal.set_mains(False)
        self.run_for(2)
        self.assertIn(K.MAINS_FAIL, self.kinds())
        self.run_for(700)
        self.assertTrue(self.c.battery_low)
        self.assertEqual(self.kinds().count(K.BATTERY_LOW), 1)
        self.hal.set_mains(True)
        self.run_for(200)
        self.assertFalse(self.c.battery_low)
        self.assertIn(K.MAINS_OK, self.kinds())

    def test_watchdog_kicked_each_tick_and_not_on_error(self):
        n = self.hal.watchdog_kicks
        self.run_for(1)
        self.assertGreater(self.hal.watchdog_kicks, n)
        self.hal.read_sensors = lambda: (_ for _ in ()).throw(RuntimeError("bus fault"))
        n = self.hal.watchdog_kicks
        with self.assertRaises(RuntimeError):
            self.c.tick()
        self.assertEqual(self.hal.watchdog_kicks, n)


class TestConfig(unittest.TestCase):
    def test_bad_thresholds_rejected(self):
        d = json.loads(json.dumps(CFG))
        d["zones"][0]["alarm_v"] = 6000
        with self.assertRaises(ConfigError):
            Config.from_dict(d)

    def test_unknown_interlock_rejected(self):
        d = json.loads(json.dumps(CFG))
        d["zones"][1]["interlock_sensor"] = "nope"
        with self.assertRaises(ConfigError):
            Config.from_dict(d)

    def test_tamper_cannot_be_bypassed_in_config(self):
        d = json.loads(json.dumps(CFG))
        d["sensors"][4]["bypassed"] = True
        with self.assertRaises(ConfigError):
            Config.from_dict(d)

    def test_unknown_key_rejected(self):
        d = json.loads(json.dumps(CFG))
        d["settings"]["exit_dely_s"] = 5
        with self.assertRaises(ConfigError):
            Config.from_dict(d)


if __name__ == "__main__":
    unittest.main()
