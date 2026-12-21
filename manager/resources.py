"""Engine pod sizes shared with the pipeline's offline quota planner."""

import json
from pathlib import Path

MODEL = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
if MODEL["schema_version"] != 1:
    raise ValueError("Unsupported emulator resource model version")
LIMIT_MULTIPLIER: float = MODEL["kubernetes_limit_multiplier"]


def resources(role: str) -> dict[str, float]:
    """ContainerSpec options. Ports themselves are set by the engine's network configuration."""
    profile = MODEL["containers"][role]
    return {"cpu": profile["cpu"], "memory": profile["memory_mib"]}
