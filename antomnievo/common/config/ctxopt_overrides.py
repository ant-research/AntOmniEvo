"""Runtime smoke overrides for the ctxopt traffic knobs.

config-local/config.yaml carries the OFFICIAL experiment parameters (full dataset,
limits, budget) — the only place they should ever be edited. Running a smoke
pass never touches the file: launch with ``CTXOPT_SMOKE=1`` and the entries
below replace the corresponding ``ctxopt:`` keys at load time. Keeping the
override table here means smoke parameters (what a smoke run *is*) stay
reviewable in code while config.yaml stays a single, always-official source.

Usage (both entry points read this):

    CTXOPT_SMOKE=1 python -m antomnievo.example.ctxopt.ctxopt
    CTXOPT_SMOKE=1 python -m antomnievo.example.ctxopt.ctxopt_map_elites
"""
import logging
import os

logger = logging.getLogger(__name__)

_env_flag = "CTXOPT_SMOKE"

# Values applied ON TOP of config.yaml's ctxopt section when the env flag is
# set. compact_smoke keeps only cases that exercised the compaction path;
# small limits keep a parallel-safety smoke run to minutes instead of hours.
_SMOKE_OVERRIDES = {
    "compact_smoke": True,
    "train_limit": 10,
    "val_limit": 4,
}


def apply_ctxopt_env_overrides(cfg: dict) -> dict:
    """Return cfg with smoke overrides applied when CTXOPT_SMOKE is truthy.

    cfg is the full parsed config.yaml mapping; only cfg["ctxopt"] is
    touched, in place and by return value. Unknown flags never apply — the
    official file alone decides everything not listed in _SMOKE_OVERRIDES.
    """
    if os.environ.get(_env_flag, "").strip().lower() not in ("1", "true", "yes"):
        return cfg
    ctxopt = cfg.setdefault("ctxopt", {})
    ctxopt.update(_SMOKE_OVERRIDES)
    logger.info(
        "CTXOPT_SMOKE=1 smoke overrides applied to config.yaml ctxopt knobs: %s",
        ", ".join(f"{k}={v!r}" for k, v in sorted(_SMOKE_OVERRIDES.items())),
    )
    return cfg
