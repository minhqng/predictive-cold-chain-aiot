"""Start the backend and its MQTT consumers with runtime settings."""
import os

import uvicorn

from integration.runtime_config import resolve_runtime_config, runtime_environment


def main() -> None:
    config = resolve_runtime_config()
    os.environ.update(runtime_environment(config, "backend"))
    uvicorn.run("coldguard_backend.main:app", host="127.0.0.1", port=config.backend_port)


if __name__ == "__main__":
    main()
