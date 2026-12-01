"""Live end-to-end validation of the Esteo/Chery protocol chain.

Runs the full read-only pipeline OUTSIDE Home Assistant so you can verify
the reverse-engineered protocol with your real account before installing
the integration:

    Headless OAuth login (phone + password) → Esteo garage → TSP credentials
    → signed realtime state query → pretty-printed vehicle status

With --commands it also opens an interactive REMOTE CONTROL test menu
(lock/unlock, engine, climate, defrost, find car, trunk, location sharing)
so every Phase 2 endpoint can be verified against the live car and the raw
TSP responses inspected/calibrated.

With --mqtt it connects to the Chery push broker (mutual TLS) and dumps
every push message for ~3 minutes, so the connection parameters and
message envelope can be verified live (e.g. while sending commands from
the Esteo app on your phone).

Usage:
    python tools/live_check.py --phone +79991234567 --password SECRET
    python tools/live_check.py --phone +79991234567 --password SECRET --loop
    python tools/live_check.py --phone +79991234567 --password SECRET --commands --pin 1234
    python tools/live_check.py --phone +79991234567 --password SECRET --mqtt
    python tools/live_check.py --direct <USER_TOKEN> --vin <VIN> --commands --pin 1234
                                              # bypass Esteo (captured token)

Requires: aiohttp  (pip install aiohttp)
          paho-mqtt for --mqtt (pip install paho-mqtt)
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    import aiohttp
except ImportError:
    print("aiohttp is required for the live check:  pip install aiohttp")
    sys.exit(1)

COMPONENT_DIR = (
    Path(__file__).resolve().parent.parent / "custom_components" / "esteo"
)

pkg = types.ModuleType("esteo")
pkg.__path__ = [str(COMPONENT_DIR)]
sys.modules["esteo"] = pkg


def load(name: str):
    spec = importlib.util.spec_from_file_location(
        f"esteo.{name}", COMPONENT_DIR / f"{name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"esteo.{name}"] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


api = load("api")
models = load("models")
mqtt_mod = load("mqtt_client")


def hr(title: str) -> None:
    print("\n" + "=" * 60)
    print(title)
    print("=" * 60)


async def mqtt_listen(account_id, vin: str, minutes: float = 3.0) -> None:
    """Connect to the Chery push broker and dump every message received."""
    account_id = str(account_id)
    hr(f"MQTT PUSH LISTENER — ssl://{mqtt_mod.MQTT_BROKER_HOST}:{mqtt_mod.MQTT_BROKER_PORT}")
    print(
        f"username:  {account_id}\n"
        f"password:  {mqtt_mod.derive_mqtt_password(account_id)}\n"
        f"client id: {mqtt_mod.mqtt_client_id(account_id, 'livetest')}\n"
        f"topic:     {mqtt_mod.mqtt_topic(account_id)}\n"
        f"vin:       {vin}"
    )
    got: list[str] = []

    def on_push(service_type: str, data: dict) -> None:
        print(f"\n--- PUSH serviceType={service_type} ---")
        print(json.dumps(data, indent=2, ensure_ascii=False))
        got.append(service_type)

    client = mqtt_mod.EsteoMqttClient(
        account_id, vin, on_push, client_suffix="livetest"
    )
    client.start()
    print(
        f"\nListening for ~{minutes:.0f} minutes "
        "(send commands from the Esteo phone app or the HA integration)…"
    )
    try:
        # wait for connect
        for _ in range(10):
            await asyncio.sleep(1)
            if client.connected:
                break
        if not client.connected:
            print("!! not connected yet — TLS/auth errors are printed by paho above")
        for _ in range(int(minutes * 60)):
            await asyncio.sleep(1)
    finally:
        client.stop()
    print(f"\n({len(got)} push message(s) received: {got or 'none'})")
    if not got:
        print(
            "No pushes — car may be asleep. Try locking/unlocking from the "
            "Esteo app while this is running."
        )


async def headless_login(session: aiohttp.ClientSession, phone: str, password: str) -> dict:
    """Headless OAuth login via phone + password (no browser)."""
    hr("STEP 1 — Headless login (phone + password)")
    tokens = await api.login_with_credentials(session, phone, password)
    print(
        f"access_token:  {tokens['access_token'][:40]}…\n"
        f"refresh_token: {str(tokens.get('refresh_token'))[:20]}…\n"
        f"expires_at:    {tokens.get('expires_at')}"
    )
    return tokens


def print_state(state: models.VehicleState) -> None:
    print(
        f"VIN:                  {state.vin}\n"
        f"Data time:            {state.timestamp}\n"
        f"Online:               {state.online}\n"
        f"Engine on:            {state.engine_on}\n"
        f"Battery SOC:          {state.soc}\n"
        f"Fuel level:           {state.fuel_level}\n"
        f"Range:                {state.range} ({state.range_source})\n"
        f"Odometer:             {state.odometer}\n"
        f"Interior temp:        {state.interior_temperature}\n"
        f"Doors locked:         {state.doors_locked}\n"
        f"Door FL/FR/RL/RR open:{state.door_fl_open}/{state.door_fr_open}"
        f"/{state.door_rl_open}/{state.door_rr_open}\n"
        f"Trunk open:           {state.trunk_open}\n"
        f"GPS:                  lat={state.gps.latitude} lon={state.gps.longitude}"
        f" valid={state.gps.valid} sat={state.gps.satellites}\n"
        f"Tires kPa FL/FR/RL/RR:{state.tire_pressure_fl}/{state.tire_pressure_fr}"
        f"/{state.tire_pressure_rl}/{state.tire_pressure_rr}"
    )
    print(f"(raw fields in latest response: {len(state.raw)})")


# ---------------------------------------------------------------------------
# Remote-control test menu (Phase 2 verification)
# ---------------------------------------------------------------------------

MENU = """\
---------------- REMOTE CONTROL TEST MENU ----------------
  [ 1] Lock doors
  [ 2] Unlock doors
  [ 3] Find car (honk & flash)
  [ 4] Engine START (10 min)
  [ 5] Engine STOP
  [ 6] Climate ON (temp + duration)
  [ 7] Climate OFF
  [ 8] Windshield defrost ON
  [ 9] Windshield defrost OFF
  [10] Rear defrost ON
  [11] Rear defrost OFF
  [12] Open trunk
  [13] Location sharing ON
  [14] Location sharing OFF
  [ l] Query location sharing state
  [ r] Raw request (custom path + extra JSON — for calibration)
  [ p] Refresh taskId (re-check control PIN)
  [ s] Poll realtime state
  [ q] Quit
----------------------------------------------------------"""


def _print_tsp_response(payload) -> None:
    """Dump a raw TSP response and hint at the success codes."""
    print("RAW TSP RESPONSE:")
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    if isinstance(payload, dict):
        code = payload.get("code")
        if str(code) == "000000":
            print(">> code 000000 = SUCCESS")
        elif str(code) == "A00079":
            print(">> code A00079 = command ACCEPTED/queued")
        elif code is not None:
            print(f">> code {code} — NOT a known success code, needs investigation")


async def _ensure_task_id(esteo, tsp, vin: str, pin: str, t_user_id=None,
                          quiet: bool = False) -> bool:
    """Check the control PIN → taskId. Tries Esteo backend, falls back to TSP.

    Prints raw responses of both endpoints so their shapes can be verified
    (suppressed with quiet=True — used before every menu command).
    """
    hr("CONTROL PIN CHECK → taskId")
    if esteo is not None:
        try:
            if not quiet:
                hr("Esteo backend: POST /telematics/v1/chery/vehicle/check-password "
                   "{password, vin, scene: 0, type: 0}")
            result = await esteo.check_control_password(vin, pin)
            if not quiet:
                print(json.dumps(result, indent=2, ensure_ascii=False)[:1000])
            task_id = result.get("taskId")
            if task_id:
                tsp.set_task_id(str(task_id))
                if not quiet:
                    print(f">> taskId obtained: {task_id}")
                return True
            if not quiet:
                print(">> no taskId in backend response")
        except Exception as err:  # noqa: BLE001
            print(f">> backend check-password failed: {type(err).__name__}: {err}")
    try:
        if not quiet:
            hr("TSP side: POST /asc/controlPasswordManage/checkPassword "
               "{vin, tUserId, channelId, password, scene, type}")
        result = await tsp.check_password(pin, t_user_id=t_user_id)
        if not quiet:
            print(json.dumps(result, indent=2, ensure_ascii=False)[:1000])
        task_id = result.get("taskId")
        if task_id:
            tsp.set_task_id(str(task_id))
            if not quiet:
                print(f">> taskId obtained: {task_id}")
            return True
        if not quiet:
            print(">> no taskId in TSP response")
    except Exception as err:  # noqa: BLE001
        print(f">> TSP check-password failed: {type(err).__name__}: {err}")
    return False


async def _run_command(desc: str, coro) -> None:
    """Send one command and dump the raw TSP response."""
    hr(f"COMMAND — {desc}")
    try:
        payload = await coro
        _print_tsp_response(payload)
    except Exception as err:  # noqa: BLE001
        print(f"COMMAND FAILED: {type(err).__name__}: {err}")


async def _raw_request(tsp) -> None:
    """Send a fully custom signed command — endpoint calibration tool."""
    hr("RAW REQUEST")
    path = input("path (e.g. /asc/vehicleControl/lockControl)> ").strip()
    if not path:
        print("aborted")
        return
    body_s = input(
        'extra JSON merged over base {vin, clientType, seq, taskId} '
        '(e.g. {"swi": "1"} — Enter for none)> '
    ).strip()
    extra = None
    if body_s:
        try:
            extra = json.loads(body_s)
        except json.JSONDecodeError as err:
            print(f"invalid JSON ({err}) — aborted")
            return
    await _run_command(f"POST {path} extra={extra!r}", tsp.send_command(path, extra))


async def command_menu(esteo, tsp, vin: str, pin_arg: str | None,
                        t_user_id=None) -> None:
    """Interactive remote-control test menu (Phase 2 live verification)."""
    print("\n" + "!" * 60)
    print("WARNING: these commands ACT ON THE REAL VEHICLE.")
    print("!" * 60)
    pin = pin_arg or input("\nControl PIN> ").strip()
    if not pin:
        print("No PIN — commands need a taskId; aborting menu.")
        return

    while not await _ensure_task_id(esteo, tsp, vin, pin, t_user_id):
        retry = input(
            "\nNo taskId obtained — commands cannot be authorized.\n"
            "Re-enter PIN (or press Enter to quit menu)> "
        ).strip()
        if not retry:
            return
        pin = retry

    # menu choices that send a TSP command — these need a FRESH taskId each
    # time (the TSP rotates the taskId after every command; reusing a consumed
    # one looks like a replay attack and may trigger a protective unbind)
    command_choices = {
        "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12", "13", "14",
    }

    while True:
        print(MENU)
        choice = input("choice> ").strip().lower()
        try:
            if choice == "q":
                return
            if choice in command_choices:
                if not await _ensure_task_id(
                    esteo, tsp, vin, pin, t_user_id, quiet=True
                ):
                    print(">> no taskId — command aborted (re-check PIN with [p])")
                    continue
            if choice == "s":
                hr("Realtime state (POST /asr/manager/realtime)")
                raw = await tsp.realtime()
                if raw:
                    print_state(models.VehicleState.from_data_pool(raw))
                else:
                    print("Empty state body — car may be asleep; try again.")
                continue
            if choice == "p":
                while not await _ensure_task_id(esteo, tsp, vin, pin, t_user_id):
                    retry = input("Re-enter PIN (Enter to quit menu)> ").strip()
                    if not retry:
                        return
                    pin = retry
                continue
            if choice == "r":
                await _raw_request(tsp)
                continue
            if choice == "l":
                hr("Query location sharing (POST /act/vehicleLocation/querySwitch)")
                try:
                    result = await tsp.query_location_sharing()
                    print(json.dumps(result, indent=2, ensure_ascii=False))
                    sw = result.get("locationSwitch") if isinstance(result, dict) else None
                    if sw is not None:
                        print(f">> locationSwitch={sw} "
                              f"({'sharing DISABLED' if str(sw) == '1' else 'sharing ENABLED'})")
                except Exception as err:  # noqa: BLE001
                    print(f"QUERY FAILED: {type(err).__name__}: {err}")
                continue
            if choice == "1":
                await _run_command("Lock doors", tsp.lock_doors())
            elif choice == "2":
                await _run_command("Unlock doors", tsp.unlock_doors())
            elif choice == "3":
                await _run_command("Find car", tsp.find_car())
            elif choice == "4":
                minutes = input("duration minutes [10]> ").strip()
                await _run_command(
                    f"Engine START ({minutes or 10} min)",
                    tsp.start_engine(int(minutes) if minutes else 10),
                )
            elif choice == "5":
                await _run_command("Engine STOP", tsp.stop_engine())
            elif choice == "6":
                temp = input("temperature °C [22]> ").strip()
                dur = input("duration minutes [10]> ").strip()
                await _run_command(
                    f"Climate ON ({temp or 22}°C, {dur or 10} min)",
                    tsp.control_climate(
                        True,
                        float(temp) if temp else 22.0,
                        int(dur) if dur else 10,
                    ),
                )
            elif choice == "7":
                await _run_command("Climate OFF", tsp.control_climate(False))
            elif choice == "8":
                await _run_command(
                    "Windshield defrost ON", tsp.control_windshield_defrost(True)
                )
            elif choice == "9":
                await _run_command(
                    "Windshield defrost OFF", tsp.control_windshield_defrost(False)
                )
            elif choice == "10":
                await _run_command("Rear defrost ON", tsp.control_rear_defrost(True))
            elif choice == "11":
                await _run_command("Rear defrost OFF", tsp.control_rear_defrost(False))
            elif choice == "12":
                await _run_command("Open trunk", tsp.open_trunk())
            elif choice == "13":
                await _run_command("Location sharing ON", tsp.set_location_sharing(True))
            elif choice == "14":
                await _run_command("Location sharing OFF", tsp.set_location_sharing(False))
            else:
                print("unknown choice")
        except Exception as err:  # noqa: BLE001
            print(f"MENU ACTION FAILED: {type(err).__name__}: {err}")
        print("\n(tip: press [s] to poll state and confirm the change took effect)")

async def diagnose(esteo, vin: str) -> None:
    """Dump every read-only activation-state endpoint (troubleshooting).

    Helps answer: what does the backend think about the telematics binding,
    the SIM, the shared permissions, and the VIN state — used to decide how
    to recover a stuck 'activate telematics / already exists' state.
    """
    checks = [
        ("check-vin (GET /vehicle/check-vin)", lambda: esteo.check_vin(vin)),
        ("vehicle authority (GET /vehicle/authority)", lambda: esteo.get_vehicle_authority(vin)),
        ("SIM state (GET /vehicle/sim-state)", lambda: esteo.get_sim_state(vin)),
        ("permissions (GET /vehicle/permissions)", lambda: esteo.get_permissions(vin)),
        ("remote-control items (GET /vehicle/remote-control/items)", lambda: esteo.get_remote_control_items(vin)),
        ("task (GET /vehicle/task)", lambda: esteo.get_task(vin)),
    ]
    for title, fn in checks:
        hr(f"DIAGNOSE — {title}")
        try:
            data = await fn()
            print(json.dumps(data, indent=2, ensure_ascii=False)[:2500])
        except Exception as err:  # noqa: BLE001
            print(f"FAILED: {type(err).__name__}: {err}")
    print(
        "\nPaste this output back for analysis. Recovery options depend on it:\n"
        "  - binding intact but PIN missing → set PIN via the app or check-password\n"
        "    scene=1 (SetNonDigitalPass) flow\n"
        "  - binding half-dead → POST /vehicle/unbind {vin, password} then redo\n"
        "    activation in the app (it will no longer say 'already exists')"
    )


RECOVER_MENU = """\
---------------- TELEMATICS RECOVERY MENU ----------------
  [1] Verify PIN (check-password scene=0) → taskId
  [2] Change PIN (TSP changePassword — needs taskId from [1])
  [3] Retrieve/reset PIN (TSP retrievePassword — semantics unclear, dump raw)
  [4] Try ACTIVATE (POST /telematics/v1/chery/account) — raw error shows
      the required body fields (NestJS validation)
  [5] Re-run diagnostics (authority / sim / permissions / …)
  [6] UNBIND telematics (POST /vehicle/unbind {vin, PIN}) — the app's
      «Отвязать телематику». Run BEFORE [4] if activate says
      'already exists'; afterwards a fresh activation can succeed.
  [7] SHARE-ACCESS re-add (POST /vehicle/authority) — «Поделиться
      доступом» with one's own phone: may re-create the lost vehicle
      binding while the telematics account exists.
  [8] Backend logout (POST /account/logout) — dump response (diagnostic)
  [q] Quit
-----------------------------------------------------------"""


async def recover_menu(esteo, tsp, vin: str, t_user_id) -> None:
    """Interactive recovery for a stuck 'activate / already exists' state."""
    if t_user_id is None:
        print("No accountId/tUserId — PIN flows need it.")
        return
    task_id: str | None = None
    while True:
        print(RECOVER_MENU)
        choice = input("choice> ").strip().lower()
        try:
            if choice == "q":
                return
            if choice == "1":
                pin = input("current control PIN> ").strip()
                hr("Verify PIN (scene=0 RemoteControl)")
                try:
                    # backend first (mirrors the app), then TSP side
                    result = await esteo.check_control_password(vin, pin)
                    print("backend:", json.dumps(result, indent=2, ensure_ascii=False)[:800])
                    task_id = result.get("taskId")
                    if not task_id:
                        result = await tsp.check_password(pin, t_user_id=t_user_id)
                        print("TSP:    ", json.dumps(result, indent=2, ensure_ascii=False)[:800])
                        task_id = result.get("taskId")
                    print(f">> taskId: {task_id}" if task_id else ">> no taskId (PIN wrong or TSP account gone)")
                except Exception as err:  # noqa: BLE001
                    print(f"FAILED: {type(err).__name__}: {err}")
            elif choice == "2":
                if not task_id:
                    print("Run [1] first — changePassword needs a taskId.")
                    continue
                new_pin = input("NEW control PIN> ").strip()
                hr("Change PIN (TSP changePassword)")
                try:
                    payload = await tsp.change_password(new_pin, t_user_id, task_id)
                    print(json.dumps(payload, indent=2, ensure_ascii=False)[:800])
                except Exception as err:  # noqa: BLE001
                    print(f"FAILED: {type(err).__name__}: {err}")
            elif choice == "3":
                pin = input("PIN to send (current)> ").strip()
                hr("Retrieve/reset PIN (TSP retrievePassword)")
                try:
                    payload = await tsp.retrieve_password(pin, t_user_id)
                    print(json.dumps(payload, indent=2, ensure_ascii=False)[:800])
                except Exception as err:  # noqa: BLE001
                    print(f"FAILED: {type(err).__name__}: {err}")
            elif choice == "4":
                skeleton = json.dumps(
                    {
                        "vin": vin,
                        "phone": "+7…",
                        "password": "PIN",
                        "language": "RU",
                        "isPrimary": True,
                    },
                    ensure_ascii=False,
                )
                body_s = input(
                    f"activate body JSON (Enter for skeleton {skeleton})> "
                ).strip()
                try:
                    body = (
                        json.loads(body_s)
                        if body_s
                        else json.loads(skeleton)
                    )
                except json.JSONDecodeError as err:
                    print(f"invalid JSON: {err}")
                    continue
                hr(f"ACTIVATE (POST /telematics/v1/chery/account) body={body}")
                try:
                    payload = await esteo.activate_telematics(body)
                    print(json.dumps(payload, indent=2, ensure_ascii=False)[:1500])
                except Exception as err:  # noqa: BLE001
                    print(f"FAILED: {type(err).__name__}: {err}")
                    print(">> the validation error above lists the required fields")
            elif choice == "5":
                await diagnose(esteo, vin)
            elif choice == "6":
                pin = input(
                    "control PIN (the one set at telematics activation)> "
                ).strip()
                confirm = input(
                    "This performs the app's «Отвязать телематику» (full "
                    "deactivation). Continue? [y/N]> "
                ).strip().lower()
                if confirm != "y":
                    print("aborted")
                    continue
                hr("UNBIND telematics (POST /telematics/v1/chery/vehicle/unbind)")
                try:
                    payload = await esteo.unbind_telematics(vin, pin)
                    print(json.dumps(payload, indent=2, ensure_ascii=False)[:1000])
                    print(">> if successful, now run [4] ACTIVATE for a clean "
                          "re-activation (then [5] to verify)")
                except Exception as err:  # noqa: BLE001
                    print(f"FAILED: {type(err).__name__}: {err}")
            elif choice == "7":
                skeleton = json.dumps(
                    {
                        "phone": "+7…",
                        "userId": None,
                        "password": "PIN",
                        "vin": vin,
                        "authorityList": None,
                        "startTime": None,
                        "endTime": None,
                    },
                    ensure_ascii=False,
                )
                body_s = input(
                    f"authority body JSON (Enter for skeleton {skeleton})> "
                ).strip()
                try:
                    body = (
                        json.loads(body_s) if body_s else json.loads(skeleton)
                    )
                except json.JSONDecodeError as err:
                    print(f"invalid JSON: {err}")
                    continue
                hr("SHARE-ACCESS re-add (POST /telematics/v1/chery/vehicle/authority)")
                try:
                    payload = await esteo.add_vehicle_authority(body)
                    print(json.dumps(payload, indent=2, ensure_ascii=False)[:1500])
                except Exception as err:  # noqa: BLE001
                    print(f"FAILED: {type(err).__name__}: {err}")
                    print(">> the validation error above lists the required fields")
            elif choice == "8":
                hr("Backend logout (POST /telematics/v1/chery/account/logout)")
                try:
                    payload = await esteo.telematics_logout()
                    print(json.dumps(payload, indent=2, ensure_ascii=False)[:800])
                except Exception as err:  # noqa: BLE001
                    print(f"FAILED: {type(err).__name__}: {err}")
            else:
                print("unknown choice")
        except Exception as err:  # noqa: BLE001
            print(f"MENU ACTION FAILED: {type(err).__name__}: {err}")


async def run(args: argparse.Namespace) -> int:
    # Login session needs unsafe cookie jar (redirect chain goes via HTTP)
    import aiohttp as _aiohttp

    jar = _aiohttp.CookieJar(unsafe=True)
    async with _aiohttp.ClientSession(cookie_jar=jar) as session:
        if args.direct:
            vin = (args.vin or "").strip().upper()
            if not vin:
                print("--direct requires --vin as well")
                return 2
            hr("DIRECT MODE — validating TSP token")
            tsp = api.CheryTspClient(session, vin, lambda: args.direct)
            raw = await tsp.realtime()
            if not raw:
                print("Empty state — token may be invalid or car asleep.")
                return 1
            print_state(models.VehicleState.from_data_pool(raw))
            if args.commands:
                # No Esteo backend in direct mode → PIN checked via TSP side
                await command_menu(None, tsp, vin, args.pin)
            return 0

        if not args.phone or not args.password:
            print("Either --phone + --password (headless login) or --direct + --vin")
            return 2

        tokens = await headless_login(session, args.phone, args.password)
        esteo = api.EsteoClient(session, lambda: tokens, lambda t: tokens.update(t))

        hr("STEP 3 — Garage (GET /telematics/v1/chery/vehicle)")
        vehicles = await esteo.get_vehicles()
        print(json.dumps(vehicles, indent=2, ensure_ascii=False)[:2000])

        hr("STEP 4 — TSP credential exchange (POST /chery/account/login)")
        creds = await esteo.login_tsp()
        print(
            f"userToken:  {str(creds.get('userToken'))[:40]}…\n"
            f"accountId: {creds.get('accountId')}\n"
            f"(full keys: {list(creds.keys())})"
        )
        user_token = creds.get("userToken")
        if not user_token:
            print("No userToken returned — cannot continue.")
            return 1
        account_id = creds.get("accountId")
        if not account_id:
            # login_tsp already tried the account-info endpoint internally —
            # show the raw response so the shape can be calibrated if needed
            hr("STEP 4b — Account info (GET /telematics/v1/chery/account)")
            try:
                info = await esteo.get_account_info()
                print(json.dumps(info, indent=2, ensure_ascii=False)[:1500])
                account_id = info.get("accountId") or info.get("tUserId")
            except Exception as err:  # noqa: BLE001
                print(f"(account info failed: {err})")
        t_user_id = None
        if account_id is not None:
            try:
                t_user_id = int(account_id)
            except (TypeError, ValueError):
                t_user_id = None

        vin = args.vin
        if not vin:
            vins = []
            for v in vehicles if isinstance(vehicles, list) else []:
                for key in ("vin", "VIN", "vehicleVin"):
                    if v.get(key):
                        vins.append(str(v[key]))
                        break
            if len(vins) == 1:
                vin = vins[0]
            elif vins:
                print("\nMultiple vehicles found — pick one:")
                for i, v in enumerate(vins):
                    print(f"  [{i}] {v}")
                vin = vins[int(input("index> "))]
            else:
                vin = input("No VIN found in garage — enter VIN manually: ").strip()
        vin = vin.strip().upper()

        if args.diagnose:
            await diagnose(esteo, vin)
            return 0

        hr("STEP 5 — Task info (GET /chery/vehicle/task?vin=…)")
        try:
            task = await esteo.get_task(vin)
            print(f"taskId: {task.get('taskId')} (createdAt: {task.get('taskIdCreatedAt')})")
        except Exception as err:  # noqa: BLE001
            print(f"(task query failed: {err})")

        tsp = api.CheryTspClient(session, vin, lambda: user_token)

        if args.recover:
            await recover_menu(esteo, tsp, vin, t_user_id)
            return 0

        async def poll_once() -> None:
            hr("STEP 6 — Realtime state (POST /asr/manager/realtime)")
            raw = await tsp.realtime()
            if not raw:
                print("Empty state body — car may be asleep; try again.")
                return
            print_state(models.VehicleState.from_data_pool(raw))

        await poll_once()

        if args.mqtt:
            if not account_id:
                print("No accountId in TSP credentials — cannot derive MQTT login.")
                return 1
            await mqtt_listen(account_id, vin)
            return 0

        if args.commands:
            await command_menu(esteo, tsp, vin, args.pin, t_user_id=t_user_id)

        if args.loop:
            print("\nPolling every 60 s — Ctrl+C to stop.")
            while True:
                await asyncio.sleep(60)
                try:
                    await poll_once()
                except KeyboardInterrupt:
                    raise
                except Exception as err:  # noqa: BLE001
                    print(f"poll failed: {err}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--phone",
        help="Esteo account phone number (e.g. +79991234567) for headless login",
    )
    parser.add_argument(
        "--password",
        help="Esteo account password for headless login",
    )
    parser.add_argument(
        "--direct", metavar="USER_TOKEN",
        help="skip Esteo OAuth; validate a captured TSP userToken directly",
    )
    parser.add_argument("--vin", help="VIN (required with --direct, optional otherwise)")
    parser.add_argument(
        "--loop", action="store_true", help="keep polling realtime state every 60 s"
    )
    parser.add_argument(
        "--commands", action="store_true",
        help="open the interactive remote-control test menu (Phase 2 verification)",
    )
    parser.add_argument(
        "--mqtt", action="store_true",
        help="connect to the Chery push broker (mutual TLS) and dump messages for ~3 min",
    )
    parser.add_argument(
        "--diagnose", action="store_true",
        help="dump read-only activation-state endpoints (authority, SIM, permissions, …)",
    )
    parser.add_argument(
        "--recover", action="store_true",
        help="interactive recovery menu for a stuck 'activate / already exists' state",
    )
    parser.add_argument(
        "--pin", help="control PIN for remote commands (else prompted interactively)"
    )
    args = parser.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130
    except Exception as err:  # noqa: BLE001
        print(f"\nFAILED: {type(err).__name__}: {err}")
        return 1


if __name__ == "__main__":
    sys.exit(main())