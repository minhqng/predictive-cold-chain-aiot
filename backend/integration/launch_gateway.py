"""Launch the USB serial gateway with explicit local runtime options."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from integration.runtime_config import (
    resolve_runtime_config, resolve_usb_binding, runtime_environment, runtime_paths, select_serial_port,
)
from integration.supervised_profile import PROFILES_BY_NAME, resolve_name
from scripts.serial_mqtt_gateway import main as gateway_main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operator-console", action="store_true")
    parser.add_argument("--trial-profile", choices=PROFILES_BY_NAME)
    parser.add_argument("--reconcile-boots", action="store_true")
    parser.add_argument("--dashboard-ai", action="store_true")
    parser.add_argument("--supervisor-grant-file", type=Path)
    parser.add_argument("--auth-recovery", action="store_true")
    parser.add_argument("--reconnect", action="store_true")
    args = parser.parse_args(argv)
    config = resolve_runtime_config()
    os.environ.update(runtime_environment(config, "gateway"))
    profile = resolve_name(args.trial_profile or config.supervised_profile)
    selection = select_serial_port(config)
    if not selection.get("port"):
        parser.error("serial port unavailable or ambiguous; set COLDGUARD_SERIAL_PORT")
    try:
        binding = resolve_usb_binding(selection["port"])
    except OSError as exc:
        parser.error(str(exc))
    paths = runtime_paths()
    forwarded = [
        "--serial-port", binding["port"], "--device-id", config.device_id,
        "--broker-host", config.broker_host, "--broker-port", str(config.broker_port),
        "--enable-downlink", "--device-envelope", "--trial-profile", profile.name,
        "--expected-usb-id", binding["usb_device"],
        "--session-file", str(paths["session"]),
        "--connection-file", str(paths["connection"]),
    ]
    if args.operator_console:
        forwarded.append("--operator-console")
    if args.reconcile_boots:
        forwarded.append("--reconcile-boots")
    if args.dashboard_ai:
        if profile.name != "TEC1000" or args.operator_console:
            parser.error("--dashboard-ai requires TEC1000 without an attended console grant")
        grant = args.supervisor_grant_file or paths["grant"]
        forwarded += ["--dashboard-ai", "--supervisor-grant-file", str(grant)]
    if args.auth_recovery:
        forwarded.append("--auth-recovery")
    if args.reconnect:
        forwarded.append("--reconnect")
    return gateway_main(forwarded)


if __name__ == "__main__":
    raise SystemExit(main())
