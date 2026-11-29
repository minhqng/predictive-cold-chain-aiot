"""Runtime STOP caller for the production Safe OFF implementation."""

from __future__ import annotations

import os

from integration.runtime_config import resolve_runtime_config, runtime_environment


def main(argv: list[str] | None = None) -> int:
    config = resolve_runtime_config()
    os.environ.update(runtime_environment(config, "safe-off"))
    from integration.safe_off import main as safe_off_main

    return safe_off_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
