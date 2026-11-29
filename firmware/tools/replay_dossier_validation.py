"""Replay the frozen hardware dossiers against their original pinned source.

The development dossiers (sensor foundation and power/RS-485/PZEM evidence
packages) were archived out of the product tree. Their validators remain
executable historical assertions: this tool materializes the pinned revision
``15026bb72f870a9fe0d5e5e9086cffdaf86d8786`` bytes for the dossiers, the
firmware tree and the recorded workflow file into a temporary replay root
inside the repository, runs the archived validators unchanged against that
frozen source, and removes the replay root afterwards.

Nothing here re-validates current hardware or current firmware: it proves the
historical dossier claims still hold against the immutable revision they were
recorded against. The current firmware contract checks live in
``firmware/tools/cg_check_firmware*.py`` and run separately.

Usage::

    python firmware/tools/replay_dossier_validation.py [--keep]

Requires a Git checkout that still contains the pinned revision's objects.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PINNED_REVISION = "15026bb72f870a9fe0d5e5e9086cffdaf86d8786"
REPLAY_SUBTREES = ("evidence/A/W02", "evidence/A/W03", "firmware", ".github")
VALIDATORS = ("evidence/A/W02/validate_w02.py", "evidence/A/W03/validate_w03.py")
REPLAY_DIR_NAME = ".dossier-replay"


def materialize(replay_root: Path) -> None:
    archive = subprocess.run(
        ["git", "archive", PINNED_REVISION, "--", *REPLAY_SUBTREES],
        cwd=REPO_ROOT, capture_output=True,
    )
    if archive.returncode:
        raise SystemExit(
            f"git archive failed for {PINNED_REVISION}: {archive.stderr.decode(errors='replace')}"
        )
    extract = subprocess.run(
        ["tar", "-x", "-C", str(replay_root)],
        input=archive.stdout, capture_output=True,
    )
    if extract.returncode:
        raise SystemExit("tar extraction of the pinned archive failed")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep", action="store_true",
                        help="keep the replay root for inspection")
    args = parser.parse_args(argv)

    replay_root = REPO_ROOT / REPLAY_DIR_NAME
    if replay_root.exists():
        shutil.rmtree(replay_root)
    replay_root.mkdir(parents=True)
    try:
        materialize(replay_root)
        failures = 0
        for validator in VALIDATORS:
            script = replay_root / validator
            if not script.is_file():
                print(f"[FAIL] pinned validator missing: {validator}")
                failures += 1
                continue
            result = subprocess.run(
                [sys.executable, str(script)],
                cwd=str(script.parent), capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
            status = "PASS" if result.returncode == 0 else "FAIL"
            print(f"[{status}] pinned dossier validator {validator}")
            if result.returncode:
                failures += 1
                tail = (result.stdout + result.stderr).strip().splitlines()
                for line in tail[-25:]:
                    print(f"        {line}")
        if failures:
            print(f"DOSSIER REPLAY: {len(VALIDATORS) - failures}/{len(VALIDATORS)} passed")
            return 1
        print(f"DOSSIER REPLAY: {len(VALIDATORS)}/{len(VALIDATORS)} passed "
              f"against revision {PINNED_REVISION[:12]}")
        return 0
    finally:
        if not args.keep:
            shutil.rmtree(replay_root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
