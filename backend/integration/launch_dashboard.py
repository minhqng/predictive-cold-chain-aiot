"""Launch the dashboard with repository-relative runtime paths."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from integration.runtime_config import resolve_runtime_config, runtime_environment


def main(argv: list[str] | None = None) -> int:
    config = resolve_runtime_config()
    os.environ.update(runtime_environment(config, "dashboard"))
    from integration.dashboard_server import main as dashboard_main

    model_dir = Path(__file__).resolve().parents[2] / "ml" / "models" / "temperature-forecast-60s-demo"
    return dashboard_main(["--model-dir", str(model_dir), *(argv or [])])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
