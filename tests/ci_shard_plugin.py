"""Deterministic file-level pytest sharding plugin for CI without extra dependencies."""

from __future__ import annotations

from pathlib import Path
import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register CI shard CLI flags."""
    group = parser.getgroup("ci-shard")
    group.addoption(
        "--ci-shard",
        action="store",
        type=int,
        default=None,
        help="Zero-based shard index to execute.",
    )
    group.addoption(
        "--ci-shard-total",
        action="store",
        type=int,
        default=1,
        help="Total number of CI shards.",
    )


def _normalized_rel_and_size(path: Path, root_path: Path) -> tuple[str, int]:
    """Return (posix_rel_path, byte_size) for deterministic shard balancing."""
    try:
        rel = path.resolve().relative_to(root_path.resolve()).as_posix()
    except ValueError:
        rel = path.as_posix()
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return rel, size


def assign_files_to_shards(
    files: dict[str, int],
    total_shards: int,
) -> dict[str, int]:
    """Deterministically assign test files to shards using greedy byte-size balancing.

    Grouping at file granularity ensures tests within the same module/class stay
    together and preserves module/class-scoped fixture behavior.
    """
    if total_shards < 1:
        raise ValueError(f"total_shards must be >= 1, got {total_shards}")
    bucket_weights = [0] * total_shards
    assignment: dict[str, int] = {}
    for rel, size in sorted(files.items(), key=lambda kv: (-kv[1], kv[0])):
        shard_idx = min(range(total_shards), key=lambda idx: (bucket_weights[idx], idx))
        assignment[rel] = shard_idx
        bucket_weights[shard_idx] += size
    return assignment


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep only items whose test file is assigned to the requested CI shard."""
    total = config.getoption("--ci-shard-total")
    shard = config.getoption("--ci-shard")
    if total == 1 and shard is None:
        return
    if total is None or total < 1:
        raise pytest.UsageError(f"--ci-shard-total must be >= 1, got {total!r}")
    if shard is None or shard < 0 or shard >= total:
        raise pytest.UsageError(
            f"--ci-shard must be an integer in [0, {total - 1}], got {shard!r}"
        )

    root_path = Path(str(config.rootpath))
    cached_meta: dict[Path, tuple[str, int]] = {}
    unique_files: dict[str, int] = {}
    item_rel: list[str] = []

    for item in items:
        raw_path = getattr(item, "path", None)
        path = Path(str(raw_path if raw_path is not None else item.fspath))
        meta = cached_meta.get(path)
        if meta is None:
            meta = _normalized_rel_and_size(path, root_path)
            cached_meta[path] = meta
        rel, size = meta
        unique_files[rel] = size
        item_rel.append(rel)

    file_to_shard = assign_files_to_shards(unique_files, total)
    selected: list[pytest.Item] = []
    deselected: list[pytest.Item] = []
    for item, rel in zip(items, item_rel):
        if file_to_shard[rel] == shard:
            selected.append(item)
        else:
            deselected.append(item)

    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected
