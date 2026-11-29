"""Launch the gateway-session controller watcher."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from integration.runtime_config import resolve_runtime_config, runtime_environment, runtime_paths


def main(argv: list[str] | None = None) -> int:
    config = resolve_runtime_config()
    os.environ.update(runtime_environment(config, "watcher"))
    from scripts.watch_gateway_session import main as watcher_main

    paths = runtime_paths()
    forwarded = [
        "--watch", "--device-id", config.device_id,
        "--dashboard-url", f"http://127.0.0.1:{config.dashboard_port}",
        "--controller-script", str(Path(__file__).with_name("launch_controller.py")),
        "--session-file", str(paths["session"]),
        "--report-dir", str(paths["ai"]),
        "--grant-file", str(paths["grant"]),
        "--clear-dir", str(paths["clear"]),
        "--interval-s", "0.5",
    ]
    if config.demo_mode == "SUPERVISED_ACTIVE":
        forwarded.append("--active")
    return watcher_main([*forwarded, *(argv or [])])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
