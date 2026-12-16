"""Generate test schemas with a pinned Codex runtime."""

import os
from pathlib import Path
import subprocess


SCHEMA_RUNTIME_VERSIONS = (
    "codex-cli 0.171.0-alpha.13.2",
    "codex-cli 0.174.0",
    "codex-cli 0.174.0-alpha.17",
    "codex-cli 0.177.1",
    "codex-cli 0.178.0-alpha.5",
)


def generate_schema(out: Path, *, experimental: bool = False) -> str:
    runtime = Path(os.environ.get("CODEX_APP_RUNTIME_CLI_PATH", ""))
    expected = " or ".join(SCHEMA_RUNTIME_VERSIONS)
    if not runtime.is_absolute() or not runtime.is_file():
        raise RuntimeError(
            "Set CODEX_APP_RUNTIME_CLI_PATH to the absolute path of the "
            f"Codex executable ({expected})."
        )

    version = subprocess.check_output([str(runtime), "--version"], text=True).strip()
    if version not in SCHEMA_RUNTIME_VERSIONS:
        raise RuntimeError(
            f"Expected {expected} from CODEX_APP_RUNTIME_CLI_PATH, got {version!r}."
        )

    command = [str(runtime), "app-server", "generate-json-schema", "--out", str(out)]
    if experimental:
        command.append("--experimental")
    subprocess.run(command, check=True)
    return version
