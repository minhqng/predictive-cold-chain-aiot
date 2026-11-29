"""One command that runs every hardware-free product check available.

    py firmware/tools/run_all_checks.py

Runs, in order:

1. the host-tool unit/integration suite (``unittest``, standard library);
2. the firmware static contract checks (sensor foundation, power/RS-485/PZEM,
   TEC commissioning, telemetry and command/ACK layers);
3. the pinned replay of the archived hardware dossiers against their original
   frozen revision (see ``replay_dossier_validation.py``).

Exit code 0 only when all layers pass. The script prints one line per check so
a reviewer can see exactly what was executed. No check compiles the firmware
or touches hardware: the compile check runs in CI (ESP-IDF container build).
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

TOOLS = pathlib.Path(__file__).resolve().parent
REPO_ROOT = TOOLS.parents[1]

STATIC_CHECKS = (
    "cg_check_firmware.py",
    "cg_check_firmware_power.py",
    "cg_check_firmware_tec.py",
    "cg_check_firmware_telemetry.py",
    "cg_check_firmware_commands.py",
)


def run(label: str, args: list[str], cwd: pathlib.Path) -> tuple[bool, str]:
    result = subprocess.run(
        [sys.executable, *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8"
    )
    return result.returncode == 0, (result.stdout or "") + (result.stderr or "")


def main() -> int:
    checks = [
        (
            "host tools: unittest suite",
            ["-m", "unittest", "discover", "-s", "tests", "-t", "tests"],
            TOOLS,
        ),
    ]
    for checker in STATIC_CHECKS:
        checks.append(
            (
                f"firmware: static contract checks ({checker})",
                [str(TOOLS / checker), "--quiet"],
                REPO_ROOT,
            )
        )
    checks.append(
        (
            "dossiers: pinned historical replay",
            [str(TOOLS / "replay_dossier_validation.py")],
            REPO_ROOT,
        )
    )

    failures = 0
    for label, args, cwd in checks:
        ok, output = run(label, args, cwd)
        marker = "PASS" if ok else "FAIL"
        print(f"[{marker}] {label}")
        if not ok:
            failures += 1
            for line in output.strip().splitlines()[-25:]:
                print(f"        {line}")

    print()
    if failures:
        print(f"PRODUCT CHECKS: {len(checks) - failures}/{len(checks)} passed - {failures} FAILED")
        print("Reminder: no check here compiles the firmware or touches hardware.")
        return 1

    print(f"PRODUCT CHECKS: {len(checks)}/{len(checks)} passed")
    print("Reminder: no check here compiles the firmware or touches hardware.")
    print("Compile check: ESP-IDF container build (see CI and the repository README).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
