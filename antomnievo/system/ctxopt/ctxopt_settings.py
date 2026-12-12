"""Lazy access to the ctxopt section of the repo-local config.yaml.

One source of deployment truth: <repo>/config-local/config.yaml (gitignored, the
same file the appworld entries read antchat creds from). Its ``ctxopt``
section carries the platform parameters (agent_code, user_id, api_key,
source_version, event_log). The ctxopt components read it themselves via
:func:`ctxopt_settings`, so entry scripts construct them with no arguments
and tests can still override everything through constructor kwargs.
"""
from __future__ import annotations

import os

import yaml

_REPO_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..")
)

_cached: dict | None = None


def ctxopt_settings() -> dict:
    """Return the ``ctxopt`` mapping (empty dict when the file is absent)."""
    global _cached
    if _cached is None:
        path = os.path.join(_REPO_ROOT, "config-local", "config.yaml")
        try:
            with open(path, encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            _cached = cfg.get("ctxopt") or {}
        except FileNotFoundError:
            _cached = {}
    return _cached
