"""ColdGuard repository hygiene guard.

Checks the full product tree (not only newly added paths) for development-only
artifacts that must not ship in the completed product:

* development-week (W01-W24) and member (A/B/C/D) identifiers in tracked
  filenames and directory names, with explicitly justified allowlists for
  frozen scientific identities;
* raw execution logs outside fixture locations;
* agent/session workflow artifacts, handoff drafts and patch debris;
* local environment and build outputs;
* credential-like files and obvious secret material.

Legitimate source, functional test fixtures, model artifacts and approved
scientific data are allowed. Inside a Git repository the guard enumerates the
would-be-committed tree (tracked plus non-ignored files), so ignored build
output never counts against the product. The guard is intentionally
conservative about content: it flags file names and a small set of
unambiguous secret patterns, not prose.

Usage::

    python ci/hygiene_guard.py [--root REPO] [--list]

Exit code 0 only when the whole tree is clean.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

WEEK_ID = re.compile(r"(?:^|[^a-z0-9])w(?:0[1-9]|1[0-9]|2[0-4])(?![0-9])", re.IGNORECASE)
MEMBER_ID = re.compile(r"(?:^|[^a-z])member[ _\-]?[abcd](?![a-z])", re.IGNORECASE)
RAW_LOG = re.compile(r"\.log$", re.IGNORECASE)
DEV_ARTIFACTS = re.compile(
    r"(?i)(^|/)(PR_BODY[^/]*|AGENTS\.md|CLAUDE\.md|[^/]*\.session|"
    r"codex[^/]*|claude[^/]*|opencode[^/]*|mistral[^/]*|[^/]*\.orig|[^/]*\.rej|[^/]*\.bak)$"
)
CREDENTIAL_FILE = re.compile(
    r"(?i)(^|/)([^/]*\.env|[^/]*passwd[^/]*|[^/]*\.pem|[^/]*\.key|[^/]*secret[^/]*)$"
)
CREDENTIAL_FILE_ALLOWED = re.compile(
    r"(?i)(\.env\.example|example[^/]*|template[^/]*|provision-dev\.sh|acl\.conf)$"
)
BUILD_OUTPUT = re.compile(r"(?i)(^|/)(__pycache__|[^/]*\.pyc|build|dist|\.venv|venv|node_modules)(/|$)")
PRIVATE_KEY = re.compile(r"-----BEGIN (?:RSA |EC )?PRIVATE KEY-----")

# Explicitly justified allowlist: the 15 frozen training-source file names are
# the immutable dataset identities recorded verbatim in the Temp60 model
# manifest (source_hashes). Renaming them would break the frozen provenance
# binding; they are retained byte-identical under the model's namespace and
# remain recoverable at the pinned revision.
TRAINING_SOURCES_PREFIX = "ml/models/temperature-forecast-60s-demo/training-sources/"
# Frozen scientific fixtures under ml/tests/fixtures keep their historical
# artifact names where those names are hash-bound inside frozen manifests
# (benchmark folds, baseline manifests, synthetic-model verdict records);
# renaming them would break the frozen provenance bindings.
FROZEN_FIXTURE_PREFIX = "ml/tests/fixtures/"
# The guard's own self-test plants a private-key sample as positive test data.
SELF_TEST_ALLOWLIST = {"ci/test_hygiene_guard.py"}

FIXTURE_DIRS = ("/fixtures/", "/tests/fixtures/", "/stub/", "/stubs/", "/mocks/")


def is_fixture(rel: str) -> bool:
    return any(d in f"/{rel}" for d in FIXTURE_DIRS)


def _tracked_files(root: Path) -> list[Path] | None:
    """Enumerate the would-be-committed tree (respects .gitignore) in a repo."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            cwd=str(root), capture_output=True,
        )
    except OSError:
        return None
    if out.returncode:
        return None
    sep = "\0"
    paths = []
    for rel in out.stdout.decode("utf-8", errors="replace").split(sep):
        if not rel:
            continue
        candidate = root / rel
        if candidate.exists():
            paths.append(candidate)
    return paths or None


def violations(root: Path) -> list[str]:
    found: list[str] = []
    tracked = _tracked_files(root)
    walker = tracked if tracked is not None else sorted(root.rglob("*"))
    for path in walker:
        if path.is_symlink():
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(".git/") or rel.startswith(".dossier-replay/"):
            continue
        if path.is_dir():
            if BUILD_OUTPUT.search("/" + rel + "/"):
                found.append(f"build output directory: {rel}")
            continue
        base = rel.rsplit("/", 1)[-1]
        if ((WEEK_ID.search(rel) or MEMBER_ID.search(rel))
                and not rel.startswith(TRAINING_SOURCES_PREFIX)
                and not rel.startswith(FROZEN_FIXTURE_PREFIX)):
            found.append(f"development identifier in path: {rel}")
        if RAW_LOG.search(base) and not is_fixture(rel):
            found.append(f"raw execution log outside fixtures: {rel}")
        if DEV_ARTIFACTS.match("/" + rel):
            found.append(f"development artifact: {rel}")
        if CREDENTIAL_FILE.match("/" + base) and not CREDENTIAL_FILE_ALLOWED.search(base) and not is_fixture(rel):
            found.append(f"credential-like file: {rel}")
        if BUILD_OUTPUT.search("/" + rel):
            found.append(f"build output: {rel}")
        if rel not in SELF_TEST_ALLOWLIST and path.suffix.lower() in {
            ".py", ".c", ".h", ".md", ".yml", ".yaml", ".json", ".toml", ".sh",
        }:
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if PRIVATE_KEY.search(text):
                found.append(f"private key material: {rel}")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--list", action="store_true", help="print each violation")
    args = parser.parse_args(argv)
    root = Path(args.root)
    found = violations(root)
    for item in found:
        print(f"[HYGIENE] {item}")
    print(f"hygiene guard: {len(found)} violation(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
