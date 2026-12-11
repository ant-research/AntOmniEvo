"""Behavior-descriptor extraction and binning for quality-diversity algorithms.

Public API (re-exported from :mod:`specs`):

- ``FeatureSpec``       — one behavior-descriptor dimension of the grid
- ``CandidateContext``  — read-only view passed to extractors
- ``default_feature_specs`` — eval.accuracy x system.latency (3 x 3)
- ``resolve_extractor`` / ``feature_value`` — name/callable -> raw value
- ``resolve_range`` / ``compute_bin``       — raw value -> bin coordinate
"""

from antomnievo.evolution_algorithm.features.specs import (
    CandidateContext,
    FeatureScale,
    FeatureSpec,
    compute_bin,
    default_feature_specs,
    feature_specs_from_config,
    feature_value,
    resolve_extractor,
    resolve_range,
)

__all__ = [
    "CandidateContext",
    "FeatureScale",
    "FeatureSpec",
    "compute_bin",
    "default_feature_specs",
    "feature_specs_from_config",
    "feature_value",
    "resolve_extractor",
    "resolve_range",
]
