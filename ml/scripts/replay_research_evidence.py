"""Verify the frozen research package against its original contract texts."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
REVISION = "15026bb72f870a9fe0d5e5e9086cffdaf86d8786"
REPORTS = Path("ml/reports/W23")
MANIFEST = REPORTS / "evidence-package-W23.json"
VERIFIER = Path("ml/scripts/w23-evidence-audit-W23.py")
CONTRACTS = {
    "docs/00-project-scope-architecture.md",
    "docs/02-aiot-closed-loop-engineering.md",
    "docs/04-team-execution-plan-coldguard.md",
}
REPLAY_TESTS = (
    Path("ml/tests/test_w23_evidence_integrity.py"),
    Path("ml/tests/test_w23_reproducibility.py"),
)
REPLAY_PINS = {
    MANIFEST: "5ebc15881df08fe934f6c37d90e79c8e022bf941f1727027a5aaaa412e688874",
    VERIFIER: "31a8378dd34f3b2239abf6891c8301cb3e564ca0304ec84d5d78c95cd4226278",
    REPLAY_TESTS[0]: "f5f9f1487a858a819a5953fae09b7471faae36cf679b5af591d70600f61c0464",
    REPLAY_TESTS[1]: "32e89e1fd3d016453c08d7b2c1397c555c702a8ad215da0bc5ecde515a552998",
}


def read_input(relative: Path, source_root: Path | None) -> bytes:
    name = relative.as_posix()
    if relative.anchor or ".." in relative.parts:
        raise ValueError(f"Research input path escapes the repository: {name}")
    if name in CONTRACTS:
        return (ROOT / "evidence" / "research-contracts" / relative.name).read_bytes()
    if source_root is not None:
        return (source_root / relative).read_bytes()
    result = subprocess.run(
        ["git", "cat-file", "blob", f"{REVISION}:{name}"],
        cwd=ROOT, capture_output=True, check=False,
    )
    if result.returncode:
        raise ValueError(
            f"Pinned Git input {REVISION}:{name} is unavailable. "
            "Supply a historical source export with --source-root."
        )
    return result.stdout


def write_input(root: Path, relative: Path, data: bytes) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def materialize(root: Path, source_root: Path | None, run_tests: bool) -> None:
    pinned = (MANIFEST, VERIFIER, *REPLAY_TESTS) if run_tests else (MANIFEST, VERIFIER)
    for relative in pinned:
        data = read_input(relative, source_root)
        if hashlib.sha256(data).hexdigest() != REPLAY_PINS[relative]:
            raise ValueError(f"Research replay input has the wrong SHA-256: {relative}")
        write_input(root, relative, data)

    manifest = json.loads((root / MANIFEST).read_bytes())
    local = {Path(entry["path"]) for entry in manifest["sources"] if entry["availability"] == "LOCAL"}
    local.update(REPORTS / name for name in manifest["reports"])
    local.add(Path(manifest["dependency_lock"]["path"]))
    for relative in sorted(local.difference(pinned)):
        write_input(root, relative, read_input(relative, source_root))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--source-root", type=Path,
        help=f"Extracted historical source tree at {REVISION}; defaults to the pinned local Git objects",
    )
    parser.add_argument("--test", action="store_true",
                        help="Run the unmodified historical integrity tests in the replay root")
    args = parser.parse_args()
    source_root = args.source_root.resolve() if args.source_root else None
    with tempfile.TemporaryDirectory(prefix="coldguard-research-") as directory:
        root = Path(directory)
        try:
            materialize(root, source_root, args.test)
        except (OSError, ValueError) as exc:
            parser.exit(1, f"Research replay: {exc}\n")
        result = subprocess.run(
            [sys.executable, str(root / VERIFIER), "--manifest", str(root / MANIFEST),
             "--root", str(root), "--out", str(args.out.resolve())],
            cwd=root,
            check=False,
        )
        if result.returncode or not args.test:
            return result.returncode

        return subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
             "-q", *(str(path) for path in REPLAY_TESTS)],
            cwd=root,
            check=False,
        ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
