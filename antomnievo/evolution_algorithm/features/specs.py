"""Behavior-descriptor extraction and binning for quality-diversity algorithms.

A ``FeatureSpec`` turns a candidate into one coordinate on the MAP-Elites
grid. All dimensions are behavior descriptors — they decide *where* a
candidate lands; fitness (``CandidateSummary.avg_score``) decides *who wins*
inside a cell, independent of the grid.

Built-in extractors cover the common descriptors:

- ``score``          → ``CandidateSummary.avg_score`` (usually the fused
  fitness; on the grid it is redundant with any latency dimension, so prefer
  a raw metric such as ``eval.accuracy`` instead)
- ``system.tokens``  → ``CandidateSummary.metrics["system.tokens"]``
- ``system.latency`` → ``CandidateSummary.metrics["system.latency"]``
- ``complexity`` / ``artifact.lines`` → total text lines across the artifact tree

Any key present in ``CandidateSummary.metrics`` (e.g. ``eval.f1``,
``system.tool_calls``, or a task-defined metric) can be used by name without
writing code. A custom callable can be supplied via ``FeatureSpec.extractor``.

Binning maps a raw value into ``[0, bins)``:

    cell = int(scaled(value) * bins), clamped to [0, bins-1]
    scaled = linear or log1p min-max between the dimension's low/high bound

``scale="log"`` is recommended for heavy-tailed descriptors such as tokens and
latency; ``scale="linear"`` for bounded scores.

NAMING MAP — the pipeline is one dimension at a time:

    resolve_extractor(spec)  Which function turns a candidate into a raw value?
    feature_value(spec, ctx) Apply it; None means "this candidate is unbinned".
    resolve_range(...)       What low/high bounds should the binning use?
    compute_bin(...)         Raw value + bounds -> one integer coordinate.

``FeatureSpec`` is the declarative config; ``CandidateContext`` is the read-only
view passed to an extractor.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from antomnievo.model.candidate_data import CandidateMeta, CandidateSummary

logger = logging.getLogger(__name__)

FeatureScale = Literal["linear", "log"]

_SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules"}
_MAX_TEXT_FILE_BYTES = 2_000_000


class FeatureSpec(BaseModel):
    """One behavior-descriptor dimension of the MAP-Elites grid."""

    name: str = Field(
        description=(
            "Descriptor name. 'score', 'system.tokens', 'system.latency', "
            "'complexity'/'artifact.lines', or any key in CandidateSummary.metrics."
        )
    )
    bins: int = Field(default=4, ge=2, description="Number of bins along this dimension.")
    value_range: tuple[float, float] | None = Field(
        default=None,
        description=(
            "Fixed [low, high] range. None means adapt from observed candidate values "
            "(the range only expands while the process is alive)."
        ),
    )
    scale: FeatureScale = Field(
        default="linear",
        description="How values are scaled before binning: linear or log1p.",
    )
    higher_is_better: bool | None = Field(
        default=None,
        description=(
            "Direction used when comparing this descriptor for Pareto dominance "
            "(elite filtering). None falls back to a name-based heuristic "
            "(cost/latency/token metrics count as lower-is-better). Set it "
            "explicitly for any domain-specific metric the heuristic cannot know."
        ),
    )
    grid: bool = Field(
        default=True,
        description=(
            "Whether this descriptor also defines a GRID (binned) dimension "
            "of the MAP-Elites archive. Every spec participates in the Pareto "
            "elite comparison regardless; grid=False means the descriptor "
            "shapes which elites survive (e.g. accuracy higher-is-better) "
            "without partitioning the archive."
        ),
    )
    extractor: Callable[[CandidateContext], float | None] | None = Field(
        default=None,
        exclude=True,
        description="Optional custom extractor overriding the built-in name lookup.",
    )


@dataclass
class CandidateContext:
    """Everything a feature extractor may read about one candidate."""

    meta: CandidateMeta
    summary: CandidateSummary
    artifact_dir: str
    all_candidates: list[tuple[CandidateMeta, CandidateSummary]] = field(default_factory=list)


def default_feature_specs() -> list[FeatureSpec]:
    """eval.accuracy x system.latency - the recommended 3 x 3 default grid.

    Uses the raw correctness metric as the descriptor instead of the fused
    ``score``, which is already the fitness and would be collinear with a
    latency dimension. Requires the evaluator to write ``eval.accuracy``
    into ``EvaluationResult.metrics``; candidates missing it are simply
    unbinned until their metrics exist.
    """
    return [
        FeatureSpec(name="eval.accuracy", bins=3, value_range=(0.0, 1.0), scale="linear"),
        FeatureSpec(name="system.latency", bins=3, scale="log"),
    ]


def feature_specs_from_config(
    entries: list[dict] | None,
    default: list[FeatureSpec] | None = None,
) -> list[FeatureSpec]:
    """Build a FeatureSpec list from config mappings (e.g. ``ctxopt.features``).

    Each entry accepts every FeatureSpec field, so a dimension is fully
    declarative: bins, scale, grid, higher_is_better, and the range mode —

    - ``value_range: [low, high]``  → FIXED bounds, used verbatim for binning;
      adaptive tracking is disabled for this dimension.
    - ``value_range`` absent/None  → ADAPTIVE bounds that track the observed
      population (expand on new extremes, converge on dead outliers).

    ``entries`` empty/None falls back to ``default``.
    """
    if not entries:
        return list(default or [])
    specs: list[FeatureSpec] = []
    for entry in entries:
        data = dict(entry)
        if data.get("value_range") is not None:
            low, high = data["value_range"]
            low, high = float(low), float(high)
            if not high > low:
                raise ValueError(
                    f"feature {data.get('name')!r}: value_range must be [low, high] "
                    f"with high > low, got [{low}, {high}]"
                )
            data["value_range"] = (low, high)
        specs.append(FeatureSpec(**data))
    return specs


def _iter_artifact_files(root: str):
    if not os.path.isdir(root):
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for filename in filenames:
            yield os.path.join(dirpath, filename)


def _artifact_lines(root: str) -> float:
    """Total text lines across the artifact tree (binary/large files skipped)."""
    total = 0
    for path in _iter_artifact_files(root):
        try:
            if os.path.getsize(path) > _MAX_TEXT_FILE_BYTES:
                continue
            with open(path, "rb") as f:
                data = f.read()
            if b"\x00" in data[:4096]:
                continue
            total += data.count(b"\n") + (0 if not data or data.endswith(b"\n") else 1)
        except OSError:
            continue
    return float(total)


def _artifact_bytes(root: str) -> float:
    """Total byte size of all files in the artifact tree."""
    total = 0
    for path in _iter_artifact_files(root):
        try:
            total += os.path.getsize(path)
        except OSError:
            continue
    return float(total)


def _artifact_files(root: str) -> float:
    """Number of files in the artifact tree."""
    return float(sum(1 for _ in _iter_artifact_files(root)))


def _extract_score(ctx: CandidateContext) -> float | None:
    """Fitness descriptor: validation average score; None before validation."""
    if not ctx.summary.score_list:
        return None
    return float(ctx.summary.avg_score)


def _metric_extractor(name: str) -> Callable[[CandidateContext], float | None]:
    """Build an extractor that reads ``CandidateSummary.metrics[name]``."""

    def _extract(ctx: CandidateContext) -> float | None:
        value = ctx.summary.metrics.get(name)
        return None if value is None else float(value)

    return _extract


def resolve_extractor(spec: FeatureSpec) -> Callable[[CandidateContext], float | None]:
    """Choose the function that produces this dimension's raw value.

    Resolution order:
      1. ``spec.extractor`` (user-supplied callable)
      2. built-in names: ``score``, ``complexity``/``artifact.lines``,
         ``artifact.bytes``, ``artifact.files``
      3. any key in ``CandidateSummary.metrics`` (e.g. ``system.tokens``)
    """
    if spec.extractor is not None:
        return spec.extractor
    if spec.name == "score":
        return _extract_score
    if spec.name in ("complexity", "artifact.lines"):
        return lambda ctx: _artifact_lines(ctx.artifact_dir)
    if spec.name == "artifact.bytes":
        return lambda ctx: _artifact_bytes(ctx.artifact_dir)
    if spec.name == "artifact.files":
        return lambda ctx: _artifact_files(ctx.artifact_dir)
    return _metric_extractor(spec.name)


def feature_value(spec: FeatureSpec, ctx: CandidateContext) -> float | None:
    """Compute one candidate's raw value for one dimension.

    Returns None when the metric is missing or the extractor raises; callers
    treat such a candidate as "unbinned" rather than crashing the search.
    """
    try:
        return resolve_extractor(spec)(ctx)
    except Exception as exc:  # a broken task extractor must not kill the search
        logger.warning("Feature %s failed for candidate %s: %s", spec.name, ctx.meta.candidate_id, exc)
        return None


def _scale_fn(scale: FeatureScale) -> Callable[[float], float]:
    if scale == "log":
        return lambda value: math.log1p(max(0.0, value))
    return lambda value: value


def resolve_range(
    spec: FeatureSpec,
    values: list[float],
    cache: dict[str, tuple[float, float]],
) -> tuple[float, float]:
    """Low/high bounds used by ``compute_bin`` for this dimension.

    Fixed ``FeatureSpec.value_range`` is used verbatim. Adaptive bounds start
    from the observed min/max and only expand during the process's lifetime, so
    a candidate's cell does not churn every time a new value arrives. A single
    observed value gets a small artificial span so it does not divide by zero.
    """
    if spec.value_range is not None:
        return spec.value_range
    if not values:
        return (0.0, 1.0)

    low, high = min(values), max(values)
    if spec.name in cache:
        cached_low, cached_high = cache[spec.name]
        low, high = min(low, cached_low), max(high, cached_high)
    if high <= low:
        # Span must be relative to the value's scale; an absolute floor
        # dwarfs small-scale features and skews every bin toward index 0.
        high = low + (abs(low) * 0.1 if low else 1e-6)
    cache[spec.name] = (low, high)
    return low, high


def compute_bin(spec: FeatureSpec, value: float, low: float, high: float) -> int:
    """Numeric coordinate: map a raw value to an index in ``[0, spec.bins)``.

    ``low``/``high`` come from ``resolve_range``. ``scale="log"`` applies
    ``log1p`` to all three points before the min-max projection, giving
    ratio-based bins instead of equal-width bins.
    """
    if high <= low:
        return 0
    scale = _scale_fn(spec.scale)
    scaled_low, scaled_high, scaled_value = scale(low), scale(high), scale(value)
    if scaled_high <= scaled_low:
        return 0
    scaled = (scaled_value - scaled_low) / (scaled_high - scaled_low)
    scaled = max(0.0, min(1.0, scaled))
    return min(spec.bins - 1, int(scaled * spec.bins))
