# fencectl: electric fence and alarm control system

Python controller for an electric fence (several zones) plus an intruder alarm (doors, windows, PIRs, tamper, panic, siren, strobe), with SMS alerts, an event log and an optional local JSON API. Runs on a Raspberry Pi, or entirely in a simulator on any computer.

## Quick start (no hardware)

```bash
python3 -m unittest discover -s tests          # 31 tests
python3 -m fencectl -c config.example.json demo   # scripted scenario in virtual time
python3 -m fencectl -c config.example.json sim    # interactive simulator, PIN 1234
```

Simulator commands: `arm [away|stay] [force]`, `disarm`, `open front_door`, `close front_door`, `fault Z1 touch` (`veg`, `touch`, `short`, `cut`, `dead`), `mains off`, `fence off Z1 5`, `status`, `events`.

## On the Raspberry Pi

```bash
sudo apt install python3-gpiozero python3-smbus2 python3-serial   # or pip install -r requirements-pi.txt
cp config.example.json config.json                                # set pins, thresholds, phone numbers
python3 -m fencectl -c config.json user add owner --admin
python3 -m fencectl -c config.json run
```
`deploy/fencectl.service` runs it at boot under systemd.

## What it does

| Area | Behaviour |
|---|---|
| Fence monitoring | Reads the far-end peak voltage of every energizer pulse per zone. `OK`, `LOW` (below `warn_v`, e.g. vegetation), `BREACH` (below `alarm_v` for `debounce_pulses` pulses: cut, short, climbing), `NO_PULSE` (energizer dead). Recovery needs `recover_pulses` good pulses. |
| Fence alarm | A breach sounds the alarm 24 hours a day (`fence_24h`), armed or not. LOW and NO_PULSE are warnings with an SMS. |
| Gate interlock | A zone can name an `interlock_sensor` (gate contact). While it is open, that zone's energizer is switched off, and it comes back when the gate closes. |
| Maintenance | Turning a fence off needs a PIN and is always timed (max `maintenance_max_min`), then it switches back on by itself. |
| Alarm | States: `DISARMED`, `EXIT_DELAY`, `ARMED` (AWAY or STAY), `ENTRY_DELAY`, `ALARM`. Doors get an entry delay, perimeter sensors are instant, interior sensors are ignored in STAY, tamper and panic are always live. Siren cuts off after `siren_max_s`; the strobe stays on until disarm. |
| Arming checks | Arming is refused if a perimeter or interior sensor is open (or tamper), unless `force`, which bypasses those sensors until the next disarm. |
| Power | Mains-fail input and battery voltage, with low-battery hysteresis. |
| Security | PINs are PBKDF2 hashed, 5 wrong tries lock the system for 5 minutes, API needs a bearer token plus a PIN, and tamper and panic cannot be bypassed. |
| Alerts | SMS through a SIM800/SIM7600-type modem, rate-limited, sent from a worker thread. Everything is logged to SQLite (`events.db`). |
| Watchdog | `kick_watchdog()` toggles a GPIO once per good control cycle. If the program hangs or a tick fails, the toggling stops. Feed the pin to a retriggerable timer (for example a 555 or a supervisor IC) that drives a trouble relay or a backup siren. |

## Wiring (matches `config.example.json`)

- **Energizer relays** (GPIO 17, 23): switch the energizer's own remote on/off input or its low-voltage supply. The energizer must be a certified unit (IEC/SANS 60335-2-76). Use opto-isolated relay boards.
- **Pulse detect** (GPIO 27, 24) and **ADC channel** (ADS1115 A0, A1): from a certified isolated HV divider and peak-hold circuit at the far end of each zone, scaled to 0-3.3 V. `fence_scale` is fence volts per ADC volt, and `peak_reset_pin` discharges the peak-hold capacitor after each reading.
- **Sensors**: each loop goes between its GPIO and ground, normally closed. A cut wire reads as triggered. Add an end-of-line resistor and an analog check if you want to tell cut from shorted loops.
- **Siren and strobe** (GPIO 5, 6) through relays. **Mains-OK** input on GPIO 19 (opto-isolated). **Battery** voltage on ADS1115 A3 through a divider.

## Safety notes

- The Pi **never generates or touches fence high voltage**. The certified energizer does that. Software only enables it and measures it.
- Electric fences are regulated: use warning signs, keep to the energizer's pulse energy limits, and follow your local rules for security fences and siren duration.
- The Pi code (`pi.py`) could not be run against real hardware here. Test every output and input on the bench before connecting a fence, and test the watchdog by killing the program.
- Keep the API on localhost, or put it behind an HTTPS reverse proxy. Set `api.token` to a long random value.

## Layout

```
fencectl/controller.py  state machine and fence logic     fencectl/sim.py   simulator
fencectl/hal.py         hardware interface                fencectl/pi.py    Raspberry Pi driver
fencectl/notify.py      SMS and console alerts            fencectl/api.py   JSON API
fencectl/auth.py        PINs and lockout                  fencectl/eventlog.py  SQLite log
```

API (`api.enabled: true`): `GET /status`, `GET /events?n=50`, `POST /arm {pin, mode, force}`, `/disarm {pin}`, `/panic`, `/fence {pin, zone, enabled, minutes}`, `/bypass {pin, sensor, on}`, with header `Authorization: Bearer <token>`.
