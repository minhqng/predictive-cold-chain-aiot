"""Verify the frozen research package against its original contract texts."""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
REPORTS = Path("ml/reports/W23")
MANIFEST = ROOT / REPORTS / "evidence-package-W23.json"
VERIFIER = Path(__file__).with_name("w23-evidence-audit-W23.py")
CONTRACTS = {
    "docs/00-project-scope-architecture.md",
    "docs/02-aiot-closed-loop-engineering.md",
    "docs/04-team-execution-plan-coldguard.md",
}
REPLAY_TESTS = (
    Path("ml/tests/test_w23_evidence_integrity.py"),
    Path("ml/tests/test_w23_reproducibility.py"),
)


def materialize(root: Path, manifest: dict) -> None:
    """Stage declared inputs for the original verifier, preserving hashed bytes."""
    local_paths = {entry["path"] for entry in manifest["sources"] if entry["availability"] == "LOCAL"}
    local_paths.update(str(REPORTS / Path(name).name) for name in manifest["reports"])
    local_paths.add(manifest["dependency_lock"]["path"])
    for name in sorted(local_paths):
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Research evidence paths must stay within the repository")
        source = ROOT / relative
        if name in CONTRACTS:
            source = ROOT / "evidence" / "research-contracts" / relative.name
        if source.is_file():
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--test", action="store_true",
                        help="Run the unmodified historical integrity tests in the replay root")
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location("research_evidence_verifier", VERIFIER)
    if spec is None or spec.loader is None:
        raise RuntimeError("Frozen research evidence verifier is unavailable")
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    manifest = verifier.load_manifest(MANIFEST)
    with tempfile.TemporaryDirectory(prefix="coldguard-research-") as directory:
        root = Path(directory)
        materialize(root, manifest)
        result = subprocess.run(
            [sys.executable, str(VERIFIER), "--manifest", str(MANIFEST),
             "--root", str(root), "--out", str(args.out.resolve())],
            check=False,
        )
        if result.returncode or not args.test:
            return result.returncode

        inputs = (VERIFIER.relative_to(ROOT), MANIFEST.relative_to(ROOT), *REPLAY_TESTS)
        for relative in inputs:
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, destination)
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
             "-q", *(str(path) for path in REPLAY_TESTS)],
            cwd=root,
            check=False,
        ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
