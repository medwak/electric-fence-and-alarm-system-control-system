from __future__ import annotations

import argparse
import getpass
import logging
import signal
import sys
import threading
import time

from .api import make_server
from .auth import Auth, AuthError
from .config import Config
from .controller import Controller, StateError
from .eventlog import EventLog
from .models import Mode, Severity
from .notify import ConsoleSink, GsmModem, Notifier, SmsSink
from .sim import FAULTS, SimHAL, VClock


def build_notifier(cfg: Config, console: bool, clock=time.monotonic, background=True):
    sinks = [ConsoleSink()] if console else []
    n = cfg.notify
    if n.get("sms_numbers") and n.get("modem_port"):
        sinks.append(SmsSink(GsmModem(n["modem_port"], n.get("baud", 115200), n.get("sim_pin", "")),
                             n["sms_numbers"]))
    return Notifier(sinks, cfg.settings.notify_min_interval_s, clock=clock, background=background,
                    site=n.get("site_name", "FENCE"))


def run_loop(ctrl: Controller, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            ctrl.tick()
        except Exception as e:   # a failing tick skips the watchdog kick, which is intended
            logging.exception("tick failed")
            try:
                ctrl.log_tick_error(e)
            except Exception:
                pass
        stop.wait(ctrl.s.tick_s)


def fmt_event(e) -> str:
    t = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e.ts))
    z = f" [{e.zone}]" if e.zone else ""
    return f"{t} {e.severity.name:<7} {e.kind}{z} {e.detail}".rstrip()


def cmd_run(a) -> int:
    cfg = Config.load(a.config)
    log = EventLog(cfg.paths["db"])
    auth = Auth(cfg.paths["users"], cfg.settings.lockout_attempts, cfg.settings.lockout_s)
    if not auth.names():
        print("No users yet. Create one with: python -m fencectl user add NAME --admin", file=sys.stderr)
        return 2
    from .pi import PiHAL   # real hardware
    hal = PiHAL(cfg)
    ctrl = Controller(cfg, hal, log, auth, build_notifier(cfg, console=True))
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    srv = None
    if cfg.api.get("enabled"):
        srv = make_server(ctrl, cfg.api.get("host", "127.0.0.1"), cfg.api.get("port", 8080),
                          cfg.api.get("token", ""))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("fencectl running. Ctrl+C to stop.")
    try:
        run_loop(ctrl, stop)
    finally:
        if srv:
            srv.shutdown()
        hal.close()
        log.close()
    return 0


HELP = """commands:
  arm [away|stay] [force]   disarm   panic   status   events [n]
  open <sensor>   close <sensor>   (simulate a sensor)
  fault <zone> <none|veg|touch|short|cut|dead>
  mains <on|off>   fence <on|off> [zone] [minutes]   bypass <sensor> <on|off>
  help   quit        (demo PIN is 1234)"""


def cmd_sim(a) -> int:
    cfg = Config.load(a.config)
    pin = "1234"
    auth = Auth(None, cfg.settings.lockout_attempts, cfg.settings.lockout_s, iterations=1000)
    auth.add_user("demo", pin, "admin")
    log = EventLog(":memory:")
    hal = SimHAL(cfg, time.monotonic)
    note = Notifier([ConsoleSink()], cfg.settings.notify_min_interval_s)   # no modem in the simulator
    ctrl = Controller(cfg, hal, log, auth, note)
    stop = threading.Event()
    threading.Thread(target=run_loop, args=(ctrl, stop), daemon=True).start()
    print("Simulator running with real-time clock.\n" + HELP)
    try:
        while True:
            try:
                parts = input("fence> ").split()
            except EOFError:
                break
            if not parts:
                continue
            c, args = parts[0].lower(), parts[1:]
            try:
                if c in ("quit", "exit"):
                    break
                elif c == "help":
                    print(HELP)
                elif c == "arm":
                    mode = Mode(args[0].upper()) if args and args[0] in ("away", "stay") else Mode.AWAY
                    ctrl.arm(pin, mode, "force" in args)
                elif c == "disarm":
                    ctrl.disarm(pin)
                elif c == "panic":
                    ctrl.panic()
                elif c in ("open", "close"):
                    hal.set_sensor(args[0], c == "open")
                elif c == "fault":
                    hal.set_fault(args[0], args[1])
                elif c == "mains":
                    hal.set_mains(args[0] == "on")
                elif c == "fence":
                    zone = args[1] if len(args) > 1 else None
                    mins = float(args[2]) if len(args) > 2 else None
                    ctrl.fence_set(pin, zone, args[0] == "on", mins)
                elif c == "bypass":
                    ctrl.bypass(pin, args[0], args[1] == "on")
                elif c == "status":
                    st = ctrl.status()
                    print(f"{st['state']} ({st['mode']}) alarm={st['alarm_reason']} "
                          f"mains={'ok' if st['mains'] else 'FAIL'} battery={st['battery_v']}V "
                          f"siren={'ON' if hal.siren else 'off'} strobe={'ON' if hal.strobe else 'off'}")
                    if st["open_sensors"]:
                        print("  open sensors:", ", ".join(st["open_sensors"]))
                    for zid, z in st["zones"].items():
                        print(f"  zone {zid:<6} {z['status']:<9} {z['volts']:>6} V  {z['name']}")
                elif c == "events":
                    for e in log.recent(int(args[0]) if args else 15):
                        print(fmt_event(e))
                else:
                    print("unknown command, type help")
            except (StateError, AuthError, ValueError, KeyError, IndexError) as e:
                print(f"error: {e}")
    finally:
        stop.set()
    return 0


def cmd_demo(a) -> int:
    """Scripted scenario in virtual time (about 15 minutes of events in under a second)."""
    cfg = Config.load(a.config)
    vc = VClock()
    auth = Auth(None, clock=vc, iterations=1000)
    auth.add_user("demo", "1234", "admin")
    log = EventLog(":memory:")
    hal = SimHAL(cfg, vc)
    base = 1_800_000_000
    note = Notifier([ConsoleSink()], 60, clock=vc, background=False)
    ctrl = Controller(cfg, hal, log, auth, note, clock=vc, wall=lambda: base + vc.t)
    step = cfg.settings.tick_s

    def run(sec):
        for _ in range(int(round(sec / step))):
            vc.advance(step)
            ctrl.tick()

    def say(msg):
        print(f"\n--- t={vc.t:6.0f}s  {msg}")

    run(10)
    say("arm AWAY")
    ctrl.arm("1234", Mode.AWAY)
    run(cfg.settings.exit_delay_s + 1)
    say("front door opens, nobody disarms")
    hal.set_sensor("front_door", True)
    run(cfg.settings.entry_delay_s + 2)
    say("owner disarms")
    ctrl.disarm("1234")
    hal.set_sensor("front_door", False)
    run(5)
    z = cfg.zones[0].id
    say(f"someone touches/climbs fence zone {z}")
    hal.set_fault(z, "touch")
    run(6)
    hal.set_fault(z, "none")
    run(8)
    say("owner clears alarm")
    ctrl.disarm("1234")
    say("vegetation grows on the fence")
    hal.set_fault(z, "veg")
    run(6)
    hal.set_fault(z, "none")
    run(6)
    say("mains power fails for 10 minutes")
    hal.set_mains(False)
    run(600)
    hal.set_mains(True)
    run(5)
    print("\n=== event log ===")
    for e in log.recent(200):
        print(fmt_event(e))
    return 0


def cmd_user(a) -> int:
    cfg = Config.load(a.config)
    auth = Auth(cfg.paths["users"])
    if a.action == "list":
        for n, r in auth.names():
            print(f"{n}\t{r}")
    elif a.action == "remove":
        auth.remove_user(a.name)
    else:
        pin = getpass.getpass("PIN (4-8 digits): ")
        if pin != getpass.getpass("Repeat PIN: "):
            print("PINs differ", file=sys.stderr)
            return 1
        auth.add_user(a.name, pin, "admin" if a.admin else "user")
        print("saved")
    return 0


def cmd_events(a) -> int:
    cfg = Config.load(a.config)
    for e in EventLog(cfg.paths["db"]).recent(a.n):
        print(fmt_event(e))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="fencectl", description="Electric fence and alarm controller")
    p.add_argument("-c", "--config", default="config.json")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run on Raspberry Pi hardware").set_defaults(fn=cmd_run)
    sub.add_parser("sim", help="interactive simulator").set_defaults(fn=cmd_sim)
    sub.add_parser("demo", help="scripted scenario in virtual time").set_defaults(fn=cmd_demo)
    u = sub.add_parser("user", help="manage PIN users")
    u.add_argument("action", choices=["add", "remove", "list"])
    u.add_argument("name", nargs="?")
    u.add_argument("--admin", action="store_true")
    u.set_defaults(fn=cmd_user)
    e = sub.add_parser("events", help="show recent events")
    e.add_argument("-n", type=int, default=30)
    e.set_defaults(fn=cmd_events)
    a = p.parse_args(argv)
    if a.cmd == "user" and a.action != "list" and not a.name:
        p.error("user add/remove needs a NAME")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
