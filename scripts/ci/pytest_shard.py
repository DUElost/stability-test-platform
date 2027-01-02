"""Deterministic file-local pytest sharding plugin for parallel CI jobs.

Partitions collected test items across ``--num-shards`` shards using greedy LPT
(largest test file first, deterministic POSIX path tie-break) so that:

1. Every collected test file stays intact on a single shard (preserving
   module/class fixture locality and avoiding redundant setup across shards).
2. The union across ``shard_id in range(num_shards)`` is an exact, pairwise
   disjoint partition of all collected items (zero drops, zero duplicates).
3. Original collection order within each shard is preserved.
4. Works under ``env -i`` with CLI flags only and zero third-party deps beyond
   pytest itself.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TypeVar

import pytest

T = TypeVar("T")


def item_file_key(item: pytest.Item) -> str:
    """Return canonical POSIX file path portion of a pytest item's nodeid."""
    return item.nodeid.split("::", 1)[0]


def select_shard_items(
    items: Sequence[T],
    *,
    shard_id: int,
    num_shards: int,
    key_fn: Callable[[T], str],
) -> tuple[list[T], list[T]]:
    """Deterministically partition *items* by file key into *num_shards* shards.

    Returns ``(selected, deselected)`` preserving original item order.
    """
    if num_shards < 1:
        raise ValueError(f"num_shards must be >= 1, got {num_shards}")
    if not (0 <= shard_id < num_shards):
        raise ValueError(f"shard_id must be in [0, {num_shards}), got {shard_id}")
    if num_shards == 1:
        return list(items), []

    counts_by_file: dict[str, int] = {}
    for item in items:
        file_key = key_fn(item)
        counts_by_file[file_key] = counts_by_file.get(file_key, 0) + 1

    ordered_files = sorted(counts_by_file.items(), key=lambda kv: (-kv[1], kv[0]))
    shard_loads = [0] * num_shards
    file_to_shard: dict[str, int] = {}
    for file_key, count in ordered_files:
        target = min(range(num_shards), key=lambda idx: (shard_loads[idx], idx))
        file_to_shard[file_key] = target
        shard_loads[target] += count

    selected: list[T] = []
    deselected: list[T] = []
    for item in items:
        if file_to_shard[key_fn(item)] == shard_id:
            selected.append(item)
        else:
            deselected.append(item)
    return selected, deselected


def _parse_shard_options(config: pytest.Config) -> tuple[int, int] | None:
    shard_id = config.getoption("--shard-id")
    num_shards = config.getoption("--num-shards")
    if shard_id is None and num_shards is None:
        return None
    if shard_id is None or num_shards is None:
        raise pytest.UsageError(
            "--shard-id and --num-shards must be provided together"
        )
    if num_shards < 1:
        raise pytest.UsageError(f"--num-shards must be >= 1, got {num_shards}")
    if not (0 <= shard_id < num_shards):
        raise pytest.UsageError(
            f"--shard-id must be in [0, {num_shards}), got {shard_id}"
        )
    return shard_id, num_shards


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("ci-shard")
    group.addoption(
        "--shard-id",
        action="store",
        type=int,
        default=None,
        help="Zero-based shard index for CI sharding.",
    )
    group.addoption(
        "--num-shards",
        action="store",
        type=int,
        default=None,
        help="Total number of shards for CI sharding.",
    )


def pytest_configure(config: pytest.Config) -> None:
    _parse_shard_options(config)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    opts = _parse_shard_options(config)
    if opts is None:
        return
    shard_id, num_shards = opts
    total_items = len(items)
    selected, deselected = select_shard_items(
        items,
        shard_id=shard_id,
        num_shards=num_shards,
        key_fn=item_file_key,
    )
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = selected
    selected_files = len({item_file_key(item) for item in selected})
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(
            f"[pytest-shard] shard {shard_id + 1}/{num_shards}: "
            f"{len(selected)}/{total_items} items across {selected_files} files"
        )
