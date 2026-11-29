"""Launch the candidate AI controller from a gateway-issued session."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from integration.runtime_config import resolve_runtime_config, runtime_environment, runtime_paths


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("shadow-only", "supervised-active"))
    parser.add_argument("--expected-boot")
    parser.add_argument("--observe-url")
    parser.add_argument("--report-dir", type=Path)
    parser.add_argument("--fault-clear-dir", type=Path)
    parser.add_argument("--supervisor-grant-file", type=Path)
    parser.add_argument("--interval-s", type=float, default=0.5)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    config = resolve_runtime_config()
    mode = args.mode or ("supervised-active" if config.demo_mode == "SUPERVISED_ACTIVE" else "shadow-only")
    active = mode == "supervised-active"
    os.environ.update(runtime_environment(config, "controller", controller_active=active))
    paths = runtime_paths()
    expected_boot = args.expected_boot or os.environ.get("CG_EXPECTED_BOOT_ID")
    if active:
        from scripts.watch_gateway_session import read_gateway_session

        session = read_gateway_session(paths["session"], config.device_id)
        if session is None:
            raise SystemExit("active controller requires a connected authenticated gateway session")
        if args.expected_boot and args.expected_boot != session["boot_id"]:
            raise SystemExit("active controller's expected boot changed before launch")
        expected_boot = session["boot_id"]
    from integration.supervised_ai_controller import main as controller_main

    forwarded = [
        "--mode", mode,
        "--observe-url", args.observe_url or f"http://127.0.0.1:{config.dashboard_port}",
        "--report-dir", str(args.report_dir or paths["ai"]),
        "--fault-clear-dir", str(args.fault_clear_dir or paths["clear"]),
        "--interval-s", str(args.interval_s),
    ]
    if expected_boot:
        forwarded += ["--expected-boot", expected_boot]
    if active:
        forwarded += ["--supervisor-grant-file", str(args.supervisor_grant_file or paths["grant"])]
    if args.once:
        forwarded.append("--once")
    return controller_main(forwarded)


if __name__ == "__main__":
    raise SystemExit(main())
