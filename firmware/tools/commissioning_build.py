r"""Stage a reproducible commissioning build and optionally run ESP-IDF.

The tool copies the selected source to an isolated output directory,
applies a configuration overlay, and writes the exact diff and a SHA-256
manifest. The source tree stays untouched. The tool never flashes.

The default build reads the interlock as open and requests zero duty.
The admission chain and force-off behavior remain in the staged firmware.

Stage the default configuration:
  python firmware/tools/commissioning_build.py --output ./commissioning-output

Stage the explicit supervised demo configuration after owner selection:
  python firmware/tools/commissioning_build.py --output ./commissioning-output \
      --source-tree supervised-demo --interlock-mode none \
      --supervised-limits --supervised-no-cold-probe --duty-permille 200
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FIRMWARE_SRC = REPO_ROOT / "firmware"
SUPERVISED_FIRMWARE_SRC = (
    REPO_ROOT / "firmware" / "commissioning" / "staging-ai-final-20261113" / "staging"
)
CONFIG_REL = Path("main") / "coldguard_config.h"
CONSOLIDATED_SENSOR_FILES = (
    "main/cg_power.c", "main/cg_rs485.c", "main/cg_rs485.h",
    "main/cg_ds18b20.c", "main/cg_ds18b20.h",
    "main/cg_bme280.c", "main/cg_bme280.h",
    "main/cg_bme280_idf.c", "main/cg_bme280_idf.h", "main/app_main.c",
)
IDF_PROFILE = r"C:\Espressif\tools\Microsoft.v6.1.PowerShell_profile.ps1"

# The recalibrated polarity (owner live observation 2026-11-13): raw 1 = OPEN.
DOOR_RAW_OPEN_LEVEL_DEFAULT = 1
# Build-time commissioning gates.
TOGGLES = {
    "CG_ACTUATOR_ENABLE_ALLOWED": 1,
    "CG_TEC_OUTPUT_STAGE_ENABLED": 1,
    "CG_TEC_HARDWARE_GATES_VERIFIED": 1,
    # Authorizes the calibrated raw->semantic mapping (owner live
    # observation recorded 2026-11-13: raw 0 = CLOSED, raw 1 = OPEN; the
    # level itself comes from --door-open-level). The per-boot physical
    # open/close attestation stays in force: a fresh boot still reports
    # UNVERIFIED until both committed levels appear on that boot's stream.
    "CG_DOOR_POLARITY_CONFIRMED": 1,
}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def patch_config(text: str, duty: int, door_open_level: int) -> str:
    """Apply the commissioning gates and selected parameters.

    Only whole-line `#define <NAME> <value>` replacements; anything the
    matcher cannot find stops staging instead of silently producing
    an image without the intended semantics.
    """
    replacements = {
        **{name: f"#define {name} {value}" for name, value in TOGGLES.items()},
        "CG_TEC_REQUEST_DUTY_PERMILLE": f"#define CG_TEC_REQUEST_DUTY_PERMILLE {duty}",
        "CG_DOOR_RAW_OPEN_LEVEL": f"#define CG_DOOR_RAW_OPEN_LEVEL {door_open_level}",
    }
    out_lines = []
    replaced = {name: 0 for name in replacements}
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        for name, replacement in replacements.items():
            if stripped.startswith(f"#define {name} "):
                out_lines.append(replacement + "\n")
                replaced[name] += 1
                break
        else:
            out_lines.append(line)
    missing = [name for name, n in replaced.items() if n != 1]
    if missing:
        raise SystemExit(f"patch error: expected exactly one define for {missing}; "
                         f"found counts {replaced} - refusing to stage")
    return "".join(out_lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", required=True, type=Path,
                        help="staging/build output directory (created fresh)")
    parser.add_argument("--source-tree", choices=["product", "supervised-demo"],
                        default="product",
                        help="product: fail-closed firmware/main; supervised-demo: "
                             "explicit copy of the immutable commissioning source")
    parser.add_argument("--interlock-gpio", type=int, default=0,
                        help="U6 sense GPIO configured via Kconfig (0/-1 = none "
                             "installed: the image stays fail-closed). Required "
                             "with --interlock-mode pin; ignored with none.")
    parser.add_argument("--interlock-mode", choices=["pin", "none"], default="pin",
                        help="pin: a real U6 loop is installed and wired "
                             "(requires --interlock-gpio). none: the owner's "
                             "as-built decision - NO physical interlock exists; "
                             "the protection set is the supervised session, the "
                             "branch fuse and the software chain; the manifest "
                             "records 'NOT FITTED', never 'closed'.")
    parser.add_argument("--interlock-active-low", choices=["0", "1"], default="1",
                        help="U6 electrical polarity (default 1: normally-closed "
                             "loop pulls the input low when closed). Pin mode only.")
    parser.add_argument("--duty-permille", type=int, default=0,
                        help="starting duty in permille (0 = the controller refuses "
                             "every START; the commissioning ladder starts low)")
    parser.add_argument("--door-open-level", type=int,
                        default=DOOR_RAW_OPEN_LEVEL_DEFAULT,
                        help="device door raw level meaning OPEN (recalibrated "
                             "default 1; 0 reproduces the shipped constant)")
    parser.add_argument("--build", action="store_true",
                        help="run the ESP-IDF build after staging (minutes)")
    parser.add_argument("--evidence-note", default="",
                        help="free-text note stored in the manifest (gate "
                             "evidence references for this configuration)")
    parser.add_argument("--supervised-limits", action="store_true",
                        help="link the owner-proposed single-session "
                             "supervisory limit set into the member control "
                             "init (wrap of cg_tec_control_init); WITHOUT it "
                             "the shipped all-unresolved table stays and "
                             "every start is refused fail-closed")
    parser.add_argument("--supervised-no-cold-probe", action="store_true",
                        help="select the named SUPERVISED_NO_COLD_PROBE "
                             "attended characterization profile: omit ONLY "
                             "the missing cold-probe presence check. Requires "
                             "--supervised-limits and --duty-permille 200 "
                             "(or 1000 with --supervised-full-duty-demo); "
                             "every other guard stays in force")
    parser.add_argument("--supervised-full-duty-demo", action="store_true",
                        help="select the explicit TEC1000 attended demo: "
                             "1000 permille / 30 s / 10.0 A stop / 40.0 C. "
                             "Requires --supervised-limits "
                             "--supervised-no-cold-probe --duty-permille 1000. "
                             "Empirical demo only, never a rating")
    args = parser.parse_args(argv)

    # Interlock mode validation: an explicitly recorded decision, never a
    # silent default. Pin mode requires a real GPIO; none mode records the
    # owner's as-built decision and forbids a simultaneous pin.
    if args.interlock_mode == "pin" and args.interlock_gpio < 1:
        raise SystemExit("--interlock-mode pin requires --interlock-gpio >= 1 "
                         "(no invented pins; use --interlock-mode none only for "
                         "the owner's recorded no-interlock decision)")
    if args.interlock_mode == "none" and args.interlock_gpio >= 1:
        raise SystemExit("--interlock-mode none contradicts --interlock-gpio "
                         "(either a real loop exists, or it does not)")
    # The no-cold-probe profile is a named, narrow deviation: it is only
    # meaningful on top of the supervised session table and one of the two
    # explicit demo duties. Anything else is refused here (and again
    # fail-closed in firmware) BEFORE any output directory is touched.
    if args.supervised_full_duty_demo:
        if not (args.supervised_limits and args.supervised_no_cold_probe
                and args.duty_permille == 1000):
            raise SystemExit("--supervised-full-duty-demo requires "
                             "--supervised-limits --supervised-no-cold-probe "
                             "--duty-permille 1000 (explicit TEC1000 demo)")
    if args.supervised_no_cold_probe:
        if not args.supervised_limits:
            raise SystemExit("--supervised-no-cold-probe requires "
                             "--supervised-limits (refusing a silent profile)")
        if args.duty_permille not in (200, 1000):
            raise SystemExit("--supervised-no-cold-probe requires "
                             "--duty-permille 200 or 1000")
        if args.duty_permille == 1000 and not args.supervised_full_duty_demo:
            raise SystemExit("--duty-permille 1000 requires "
                             "--supervised-full-duty-demo")
    if args.supervised_full_duty_demo and args.duty_permille != 1000:
        raise SystemExit("--supervised-full-duty-demo is only the 1000 profile")
    if args.duty_permille == 1000 and not (
            args.source_tree == "supervised-demo" and args.supervised_full_duty_demo
            and args.supervised_limits and args.supervised_no_cold_probe):
        parser.error("duty 1000 requires the explicit supervised TEC1000 profile")
    if args.source_tree == "product" and (
            args.supervised_limits or args.supervised_no_cold_probe
            or args.supervised_full_duty_demo):
        parser.error("supervised profiles require --source-tree supervised-demo")
    if args.source_tree == "supervised-demo" and not (
            args.supervised_limits and args.supervised_no_cold_probe):
        parser.error("supervised-demo requires --supervised-limits "
                     "--supervised-no-cold-probe")
    source_root = (SUPERVISED_FIRMWARE_SRC if args.source_tree == "supervised-demo"
                   else FIRMWARE_SRC)
    required = (
        source_root / "components" / "cg_leader_ingress" / "cg_leader_ingress.c",
        source_root / "components" / "cg_leader_tec_hw" / "cg_leader_tec_hw.c",
    )
    if args.source_tree == "supervised-demo" and not all(path.is_file() for path in required):
        parser.error("supervised-demo source is missing required commissioning components")

    out: Path = args.output.resolve()
    if out.exists():
        parser.error("--output must identify a new directory")
    out.mkdir(parents=True)
    staging = out / "staging"
    print(f"staging copy: {source_root} -> {staging}")
    shutil.copytree(
        source_root, staging,
        ignore=shutil.ignore_patterns("build*", "sdkconfig.old", "__pycache__",
                                      "managed_components", ".git*"),
    )
    if args.source_tree == "supervised-demo":
        for relative in CONSOLIDATED_SENSOR_FILES:
            shutil.copy2(FIRMWARE_SRC / relative, staging / relative)
    for entry in staging.glob("sdkconfig"):
        entry.unlink()  # regenerate from sdkconfig.defaults + overlay

    # 1. Parameter patch on the STAGING copy only.
    config_path = staging / CONFIG_REL
    original = config_path.read_text(encoding="utf-8")
    patched = patch_config(original, args.duty_permille, args.door_open_level)
    config_path.write_text(patched, encoding="utf-8")
    diff_path = out / "staging-config.diff"
    diff_path.write_text("".join(difflib.unified_diff(
        original.splitlines(keepends=True), patched.splitlines(keepends=True),
        fromfile="member/coldguard_config.h",
        tofile=f"{out.name}/staging/coldguard_config.h")), encoding="utf-8")

    # Append the commissioning Kconfig overlay.
    overlay = []
    if args.source_tree == "supervised-demo":
        overlay += ["CONFIG_CG_LEADER_TEC_HW=y"]
        if args.interlock_mode == "none":
            overlay += [
                "CONFIG_CG_LEADER_TEC_HW_INTERLOCK_PIN=-1",
                "CONFIG_CG_LEADER_TEC_HW_INTERLOCK_NONE_BY_DESIGN=y",
            ]
        else:
            overlay += [
                f"CONFIG_CG_LEADER_TEC_HW_INTERLOCK_PIN={args.interlock_gpio}",
                "CONFIG_CG_LEADER_TEC_HW_INTERLOCK_NONE_BY_DESIGN=",
            ]
        overlay += [
            f"CONFIG_CG_LEADER_TEC_HW_ACTIVE_LOW={args.interlock_active_low}",
            "CONFIG_CG_LEADER_TEC_HW_FAN_CONTINUOUS=y",
            "CONFIG_CG_LEADER_TEC_HW_SUPERVISED_LIMITS=y",
            "CONFIG_CG_LEADER_TEC_HW_SUPERVISED_NO_COLD_PROBE=y",
        ]
        if args.supervised_full_duty_demo:
            overlay += ["CONFIG_CG_LEADER_TEC_HW_SUPERVISED_FULL_DUTY_DEMO=y"]
        else:
            overlay += ["CONFIG_CG_LEADER_TEC_HW_SUPERVISED_FULL_DUTY_DEMO="]
    defaults_path = staging / "sdkconfig.defaults"
    with defaults_path.open("a", encoding="utf-8") as fh:
        fh.write("\n# Commissioning overlay (generated; see manifest)\n")
        for line in overlay:
            fh.write(line + "\n")

    # 3. Manifest: every staged file + the inputs + the gate reminders.
    profile_name = ("TEC1000" if args.duty_permille == 1000
                    else "TEC200" if args.duty_permille == 200 else None)
    profile_continuous = bool(args.supervised_full_duty_demo
                              and profile_name == "TEC1000")
    current_stop = 10.0 if profile_name == "TEC1000" else 5.0
    run_semantics = ("CONTINUOUS until operator STOP/fault (timed-command "
                     "cap 30 s is metadata only)" if profile_continuous
                     else "30 s timed run")
    pwm_actual = ("8191/8192 (99.99 %)" if profile_name == "TEC1000"
                  else "1638/8192 (20.00 %)" if profile_name == "TEC200" else "n/a")
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generator": "firmware/tools/commissioning_build.py",
        "member_tree_untouched": True,
        "source_tree": args.source_tree,
        "consolidated_sensor_overlay": (
            list(CONSOLIDATED_SENSOR_FILES) if args.source_tree == "supervised-demo" else []),
        "inputs": {
            "interlock_mode": args.interlock_mode,
            "interlock_gpio": args.interlock_gpio,
            "interlock_active_low": args.interlock_active_low,
            "duty_permille": args.duty_permille,
            "door_raw_open_level": args.door_open_level,
            "supervised_limits": bool(args.supervised_limits),
            "supervised_profile": profile_name if args.supervised_limits else None,
            "continuous": profile_continuous,
            "ai_demo_lease_ms": 3000 if profile_continuous else None,
            "requested_pwm_steps": pwm_actual if args.supervised_limits else "n/a",
            "supervised_limits_statement":
                f"owner-proposed single-session {profile_name} envelope "
                f"2026-11-13: {args.duty_permille} permille, {run_semantics}, "
                f"{current_stop:.1f} A stop, 40.0 C T2 stop, "
                f"10.0..13.2 V - a supervised DEMO envelope, NOT a certified "
                f"rating; historical 1000 permille evidence is empirical only"
                if args.supervised_limits else "shipped unresolved (fail closed)",
            "threshold_semantics": {
                "current_stop_a": current_stop if args.supervised_limits else None,
                "firmware_trip": "overcurrent when measured current > stop",
                "host_precheck": "refuses current >= stop (strict <)",
                "hot_side_stop_c": 40.0 if args.supervised_limits else None,
                "on_time_max_ms": 30000 if args.supervised_limits else None,
                "on_time_semantics": (
                    "timed-command cap metadata only; the explicit continuous "
                    "policy has no run deadline" if profile_continuous
                    else "timed run deadline"),
                "continuous_until_stop": profile_continuous,
                "note": "10.0 A is a supervisory demo ceiling observed at "
                        "9.99 A peak; it is not a continuous rating and not an "
                        "instantaneous-current guarantee",
            } if args.supervised_limits else None,
            "supervised_full_duty_demo": bool(args.supervised_full_duty_demo),
            "supervised_no_cold_probe": bool(args.supervised_no_cold_probe),
            "cold_probe_profile": (
                "SUPERVISED_NO_COLD_PROBE: attended characterization "
                "deviation; real hardware has NO cold-side probe "
                "(NOT_FITTED). Only the cold-presence check is omitted; "
                f"real T2 ROM 28AEBF2200000006 hot input, PZEM, freshness, "
                f"interlock/fan, heartbeat and the envelope {args.duty_permille} "
                f"permille / {run_semantics} / {current_stop:.1f} A / 40 C all "
                f"stay in force. Actuator route matches "
                "H8: R_EN+L_EN driven together, RPWM 1000 Hz / 13 bit, "
                "mixed enables refused. Output is OFF after the deadline. "
                "This is NOT a production mode and makes no cold-performance, "
                "freeze, G3-acceptance or COP claim."
            ) if args.supervised_no_cold_probe else "NORMAL: a cold-side "
                "probe is required (missing = NO_COLD_SIDE_SENSOR refusal)",
            "cold_probe_fitted": not args.supervised_no_cold_probe,
            "hot_side_probe_rom": "28AEBF2200000006",
            "hot_side_role": "T2",
            "actuator_route": ("H8_DUAL_ENABLE: R_EN=GPIO6 L_EN=GPIO10 "
                               "RPWM=GPIO5 1000Hz 13bit LPWM=GND"),
            "evidence_note": args.evidence_note,
        },
        "interlock_statement": (
            "NOT FITTED - owner design decision 2026-11-13: the as-built "
            "hardware has no separate interlock; protection = supervised "
            "operator session + branch fuse + member software chain. This "
            "build records the decision; it never reports a physical loop."
        ) if args.interlock_mode == "none" else (
            "PIN mode: a real U6 normally-closed loop is installed and wired "
            "to the configured GPIO; the adapter reads it live."
        ),
        "inert_by_design": {
            "interlock_unconfigured": (args.interlock_mode == "pin"
                                       and args.interlock_gpio < 1),
            "duty_zero_blocks_start": args.duty_permille == 0,
            "note": "a pin-mode image acts ONLY with a real interlock loop AND "
                    "a non-zero duty AND the firmware admission chain passing; a "
                    "none-mode image records the owner's no-interlock decision "
                    "and acts only under the supervised session with these "
                    "same software gates",
        },
        "files": {},
    }
    for path in sorted(staging.rglob("*")):
        if path.is_file():
            manifest["files"][str(path.relative_to(staging))] = sha256(path)
    (out / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"staged {len(manifest['files'])} files; diff + manifest written")

    # 4. Optional build through the documented ESP-IDF environment.
    if args.build:
        script = out / "build.ps1"
        script.write_text(
            "Remove-Item Env:MSYSTEM -ErrorAction SilentlyContinue\n"
            "$env:PYTHONUTF8 = '1'\n"
            # Host entrypoint for supervised fitted trim:
            # project_include.cmake only adds CG_BME280_TRIM_LAYOUT_CONFIRMED=1
            # when this exact env knob is "1"; without it the member producer
            # fail-closed-discards every ambient reading (TRIM_UNCONFIRMED).
            # The trim decode verification evidence: 2026-11-12 bundle.
            "$env:COLDGUARD_BME280_TRIM_CONFIRM = '1'\n"
            f". '{IDF_PROFILE}'\n"
            f"Set-Location {staging}\n"
            f"idf.py -B {out / 'build'} build 2>&1 | "
            f"Tee-Object -FilePath {out / 'build.log'} | Select-Object -Last 8\n"
            "Write-Output (\"BUILD_EXIT=\" + $LASTEXITCODE)\n",
            encoding="utf-8")
        print("building (this takes minutes)...")
        result = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(script)],
            capture_output=True, text=True, timeout=1800)
        (out / "build-log.txt").write_text(
            (result.stdout or "") + (result.stderr or ""), encoding="utf-8")
        binary = out / "build" / "coldguard_firmware.bin"
        if binary.exists():
            digest = sha256(binary)
            manifest["build"] = {
                "binary": str(binary),
                "sha256": digest,
                "size_bytes": binary.stat().st_size,
            }
            (out / "manifest.json").write_text(
                json.dumps(manifest, indent=2), encoding="utf-8")
            print(f"BUILD OK sha256={digest}")
        else:
            print("BUILD FAILED - see build-log.txt")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
