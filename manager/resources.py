"""Engine pod sizes shared with the pipeline's offline quota planner."""

import json
from pathlib import Path

MODEL = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
if MODEL["schema_version"] != 2:
    raise ValueError("Unsupported emulator resource model version")
LIMIT_MULTIPLIER: float = MODEL["kubernetes_limit_multiplier"]


def resources(role: str, *, client_count: int | None = None) -> dict[str, float]:
    """ContainerSpec options. Ports themselves are set by the engine's network configuration."""
    profile = MODEL["containers"][role]
    options = {"cpu": profile["cpu"], "memory": profile["memory_mib"]}
    if "cpu_limit" in profile:
        options["cpu_limit"] = profile["cpu_limit"]
    if small := profile.get("small_run"):
        if client_count is None:
            raise ValueError(f"{role} requires the scenario's client count")
        if client_count <= small["max_clients"]:
            options["cpu_limit"] = small["cpu_limit"]
    return options
