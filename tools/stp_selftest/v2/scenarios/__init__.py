"""Zero-conflict scenario registry for V2 digital-twin harness (Unit 2 + Unit 3)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .smoke_s0 import SCENARIO_DESCRIPTION as S0_DESCRIPTION
from .smoke_s0 import SCENARIO_NAME as S0_NAME
from .smoke_s0 import judge_s0, run_s0


@dataclass(frozen=True)
class ScenarioSpec:
    """Registered digital-twin scenario runner + offline deterministic judge."""

    name: str
    description: str
    run: Callable[..., dict[str, Any]]
    judge: Callable[..., tuple[list[str], list[str]]]


try:
    from .registry import EXTRA_SCENARIOS
except ImportError:
    EXTRA_SCENARIOS = {}


S0_SCENARIO = ScenarioSpec(
    name=S0_NAME,
    description=S0_DESCRIPTION,
    run=run_s0,
    judge=judge_s0,
)

BUILTIN_SCENARIOS: dict[str, ScenarioSpec] = {
    S0_SCENARIO.name: S0_SCENARIO,
}


def _normalize_extra(name: str, entry: Any) -> ScenarioSpec:
    if isinstance(entry, ScenarioSpec):
        return entry
    if isinstance(entry, Mapping):
        run_fn = entry.get("run")
        judge_fn = entry.get("judge")
        if not callable(run_fn) or not callable(judge_fn):
            raise TypeError(f"EXTRA_SCENARIOS[{name!r}] must provide callable 'run' and 'judge'")
        return ScenarioSpec(
            name=str(entry.get("name") or name),
            description=str(entry.get("description") or name),
            run=run_fn,
            judge=judge_fn,
        )
    raise TypeError(f"Unsupported EXTRA_SCENARIOS entry for {name!r}: {type(entry).__name__}")


def _build_registry() -> dict[str, ScenarioSpec]:
    merged: dict[str, ScenarioSpec] = dict(BUILTIN_SCENARIOS)
    if isinstance(EXTRA_SCENARIOS, Mapping):
        for name, entry in EXTRA_SCENARIOS.items():
            spec = _normalize_extra(str(name), entry)
            merged[spec.name] = spec
    return merged


SCENARIOS: dict[str, ScenarioSpec] = _build_registry()

__all__ = [
    "BUILTIN_SCENARIOS",
    "EXTRA_SCENARIOS",
    "S0_SCENARIO",
    "SCENARIOS",
    "ScenarioSpec",
]
