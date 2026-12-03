from __future__ import annotations

import json
import logging
import os

from antomnievo.dataset.ctxopt.longbench_data_inst import LongbenchDataInst

logger = logging.getLogger(__name__)

# Default paths into the external agentbase checkout.
_DEFAULT_AGENTBASE_ROOT = os.path.expanduser("~/work/agentbase")
_DEFAULT_SPLITS_DIR = os.path.join(
    _DEFAULT_AGENTBASE_ROOT, "local", "docs", "longbench-splits-sorted"
)
_DEFAULT_CASES_DIR = os.path.join(
    _DEFAULT_AGENTBASE_ROOT, "local", "longbench-demo", "cases.d"
)


def _load_split_records(split_file: str) -> list[dict]:
    """Load a metrics-enriched split file (a JSON array of records).

    Each record looks like::

        {"case_id": "lb2-66f3e473821e116aacb2fa73", "elapsed_seconds": 9.504,
         "context_tokens": 45000, "compact_calls": 0,
         "input_tokens": 136122, "accuracy": 0}
    """
    with open(split_file, encoding="utf-8") as f:
        records = json.load(f)
    if not isinstance(records, list) or not records:
        raise ValueError(f"split file {split_file} must be a non-empty JSON array")
    return records


def _load_case_file(cases_dir: str, case_id: str) -> dict:
    """Load a single per-case JSON file from the cases directory (lazy)."""
    case_path = os.path.join(cases_dir, f"{case_id}.json")
    with open(case_path, encoding="utf-8") as f:
        return json.load(f)


def load_ctxopt_dataset(
    split_file: str,
    cases_dir: str = _DEFAULT_CASES_DIR,
    compact_smoke: bool = False,
) -> list[LongbenchDataInst]:
    """Load one split (``train.json``/``val.json``/``test.json``) as data insts.

    Case bodies are loaded lazily from ``cases.d/<case_id>.json`` so the full
    281MB dataset is never read into memory; only the fields the framework
    needs are carried on the inst.

    With ``compact_smoke=True`` only cases whose split record shows
    ``compact_calls > 0`` are returned, in split order. The split is
    stratified (domain×difficulty), so head cases sit far below the
    compression threshold and a smoke run on them would never exercise
    the compaction path this experiment exists to tune.
    """
    records = _load_split_records(split_file)
    if compact_smoke:
        records = [r for r in records if r.get("compact_calls")]
        if not records:
            raise ValueError(
                f"compact_smoke selected an empty set from {split_file}: "
                f"no record has compact_calls > 0"
            )
    instances: list[LongbenchDataInst] = []
    for record in records:
        case_id = record["case_id"]
        try:
            case = _load_case_file(cases_dir, case_id)
        except FileNotFoundError:
            logger.warning("case file for %s not found under %s, skipping", case_id, cases_dir)
            continue
        instances.append(
            LongbenchDataInst(
                id=case["id"],
                query=case["query"],
                golden_answer=case.get("golden_answer", ""),
                required_facts=list(case.get("required_facts") or []),
                forbidden_facts=list(case.get("forbidden_facts") or []),
            )
        )
    return instances


def load_ctxopt_split(
    splits_dir: str = _DEFAULT_SPLITS_DIR,
    cases_dir: str = _DEFAULT_CASES_DIR,
    val_split_file: str = "val.json",
    compact_smoke: bool = False,
) -> tuple[list[LongbenchDataInst], list[LongbenchDataInst]]:
    """Load train and validation datasets from the LongBench split directory.

    Returns ``(train_instances, val_instances)``. Cases present in the split
    but missing from the cases directory are skipped with a warning, so the
    loader never silently invents data. ``compact_smoke`` is forwarded to
    both splits (see ``load_ctxopt_dataset``).
    """
    train = load_ctxopt_dataset(
        os.path.join(splits_dir, "train.json"), cases_dir, compact_smoke=compact_smoke
    )
    val = load_ctxopt_dataset(
        os.path.join(splits_dir, val_split_file), cases_dir, compact_smoke=compact_smoke
    )
    logger.info(
        "Loaded ctxopt split from %s: train=%d, val=%d", splits_dir, len(train), len(val),
    )
    return train, val
