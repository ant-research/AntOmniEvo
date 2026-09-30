from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from pathlib import Path

from antomnievo.interface.data_inst import DataInst
from antomnievo.interface.evaluator import Evaluator
from antomnievo.model.evaluation_result import EvaluationResult
from antomnievo.model.system_result import SystemResult

logger = logging.getLogger(__name__)


_ADCONFIG_SCORING_CRITERIA_DETERMINISTIC = """\
Ad-Config Change Accuracy (strict pass/fail, deterministic — no LLM):

The predicted `textproto_edit_result` (config_name / base_config_version /
target_config / edit_descriptions) is compared against the gold
`expected.artifact.changes[0]`. Both are parsed as protobuf and compared
field-by-field with strict equality.

- 1.0 = exact match: correct config_name, base_version, app/env, target_type,
  AND the edited target_config.
- 0.0 = no artifact produced (missed edit — agent blocked, baseline unreadable,
  or MCP unavailable) OR any wrong/extra edit (wrong field value, missing field,
  unexpected field).

The per-case `reason` names which field is missing / wrong-valued / unexpected.
"""

_ADCONFIG_SCORING_CRITERIA_ALL = """\
Ad-Config Change Score (eval-stage=all; per case a 0-100 score, reported in [0,1]).

Three additive components:

- Correctness (55, dominant): 55 if the predicted `textproto_edit_result`
  (config_name / base_config_version / target_config / edit_descriptions)
  matches the gold `expected.artifact.changes[0]` under strict protobuf
  field-by-field equality — a semantic LLM judge may rescue strict-fail
  mismatches that are semantically equivalent; 0 otherwise (no artifact
  produced, or any wrong / missing / extra field).
- Process judge (30): an LLM judge grades the run trajectory —
  trajectory_quality (<=15), missing_info_handling (<=5), error_handling (<=10).
  Partial credit: a case with a wrong config can still score up to 0.45 here.
- Runtime (15): latency band (<=10: <=3min -> 10, <=5min -> 7, <=8min -> 4,
  <=10min -> 1, else 0) + total-token band (<=5: <=1.1M -> 5, <=1.75M -> 4,
  <=2.1M -> 3, <=2.25M -> 1, else 0). Faster runs with fewer tokens score more.

The per-case `reason` is the LLM judge's reason when available, else the
field-level accuracy failure detail (which field is missing / wrong / unexpected).

"""


class AdConfigEvaluator(Evaluator):
    """Evaluator for ad-config that shells out to the business project's
    ``scripts/evaluate.py`` (which delegates to the project's own eval pipeline).

    Overrides ``evaluate_batch`` to run ONE ``evaluate.py`` subprocess per batch
    (reads ``--predictions`` predictions.jsonl + ``--cases`` gold cases, writes
    ``<output>/<run_id>/eval_summary.json`` / ``eval_results.jsonl``), then reads
    ``eval_results.jsonl`` back and builds an :class:`EvaluationResult` per data_id.
    Default stage is ``all`` (accuracy + LLM process judge + runtime — matches the
    business project's own default); ``deterministic`` (no LLM) is the cheap option
    for smoke runs. evaluate.py exits 0 even when the score is below threshold
    (a threshold-miss is a valid result, not a failure); rc!=0 means the eval
    pipeline itself failed.
    """

    def __init__(
        self,
        *,
        evaluate_script: str,
        python_path: str,
        schema_manifest: str | None = None,
        adrtbcore_repo: str | None = None,
        eval_stage: str = "all",
        accuracy_threshold: float | None = None,
        timeout: int = 3700,
        extra_args: list[str] | None = None,
    ):
        """
        Args:
            evaluate_script: abs path to the business project's ``scripts/evaluate.py``.
            python_path: abs path to the business project's venv python
                (``.venv/bin/python``); evaluate.py + its deps run there.
            schema_manifest: pre-built schema manifest jsonl (covering the cases the
                optimizer will evaluate) passed via ``--schema-manifest`` — needed to
                SKIP the schema-source stage: this project's cases carry `code_version`
                only in replay context, not as a structured change field, so without a
                pre-built manifest the schema-source stage fails with "missing
                code_version". ``None`` → evaluate.py runs that stage (fails on this
                project's cases shape).
            adrtbcore_repo: project source repo for ``--adrtbcore-repo`` (schema source
                autofill / fallback). ``None`` → omit.
            eval_stage: ``all`` (default; accuracy + LLM process-judge + semantic +
                runtime — matches the business project's DEFAULT_EVAL_STAGE) or
                ``deterministic`` (no LLM; cheap, for smoke runs).
            accuracy_threshold: optional ``--accuracy-threshold`` override.
            timeout: subprocess timeout seconds. Must exceed the inner run_offline.py
                timeout (3600s) so slow ``all``-stage runs (LLM judges per case)
                finish; default 3700.
            extra_args: extra CLI args appended to the evaluate.py command.
        """
        super().__init__()
        self.evaluate_script = evaluate_script
        self.python_path = python_path
        self.schema_manifest = schema_manifest
        self.adrtbcore_repo = adrtbcore_repo
        self.eval_stage = eval_stage
        self.accuracy_threshold = accuracy_threshold
        self.timeout = timeout
        self.extra_args = list(extra_args or [])

    def scoring_criteria(self) -> str:
        if self.eval_stage == "deterministic":
            return _ADCONFIG_SCORING_CRITERIA_DETERMINISTIC
        return _ADCONFIG_SCORING_CRITERIA_ALL

    async def _evaluate(self, data_inst: DataInst, system_result: SystemResult) -> EvaluationResult:
        # Batch-subprocess path: the optimizer calls evaluate_batch with output_dir +
        # predictions_path + cases_path. Per-instance _evaluate is intentionally unsupported.
        raise NotImplementedError(
            "AdConfigEvaluator runs via evaluate_batch (one evaluate.py subprocess per batch). "
            "Per-instance _evaluate is not supported — use an Optimizer subclass that threads "
            "output_dir + predictions_path + cases_path through evaluate_batch."
        )

    async def evaluate_batch(
        self,
        data_list: list[DataInst],
        system_results: list[SystemResult],
        *,
        output_dir: str,
        predictions_path: str,
        cases_path: str,
        **kwargs,
    ) -> list[EvaluationResult]:
        """Run evaluate.py for the batch under one subprocess, then read eval_results.jsonl.

        The caller (an ``Optimizer`` subclass) passes ``predictions_path`` (the
        System's ``<gen_dir>/predictions.jsonl``), ``cases_path`` (the batch cases
        jsonl with FULL rows + gold), and ``output_dir`` (isolated per candidate per
        batch). ``system_results`` is NOT consumed — scoring reads the predictions
        file (authoritative).

        A fixed ``--run-id eval`` is passed so the result path is deterministic:
        evaluate.py writes ``<output_dir>/eval/eval_results.jsonl`` (+ eval_summary.json).
        """
        if not data_list:
            return []

        cmd = [
            self.python_path, self.evaluate_script,
            "--predictions", predictions_path,
            "--cases", cases_path,
            "--output", output_dir,
            "--run-id", "eval",
            "--eval-stage", self.eval_stage,
        ]
        if self.schema_manifest:
            cmd.extend(["--schema-manifest", self.schema_manifest])
        if self.adrtbcore_repo:
            cmd.extend(["--adrtbcore-repo", self.adrtbcore_repo])
        if self.accuracy_threshold is not None:
            cmd.extend(["--accuracy-threshold", str(self.accuracy_threshold)])
        cmd.extend(self.extra_args)

        logger.info("Running ad-config evaluate: %s", " ".join(cmd))

        loop = asyncio.get_running_loop()
        proc: subprocess.CompletedProcess | None = None
        try:
            proc = await loop.run_in_executor(
                None,
                lambda: subprocess.run(cmd, capture_output=True, timeout=self.timeout),
            )
        except subprocess.TimeoutExpired:
            logger.error("ad-config evaluate timed out after %ss", self.timeout)

        if proc is not None and proc.returncode != 0:
            stderr = proc.stderr.decode(errors="replace")[:3000] if proc.stderr else ""
            logger.error("ad-config evaluate failed rc=%s: %s", proc.returncode, stderr)

        details_by_id = self._read_details(Path(output_dir) / "eval" / "eval_results.jsonl")
        metric_name = "ad_config_deterministic" if self.eval_stage == "deterministic" else f"ad_config_{self.eval_stage}"

        results: list[EvaluationResult] = []
        for data_inst in data_list:
            case_id = str(data_inst.id)
            d = details_by_id.get(case_id)
            if d is not None:
                score = float(d.get("score", 0.0))
                if score < 0.0:
                    score = 0.0
                elif score > 1.0:
                    score = 1.0
                reason = str(d.get("reason") or "")
                if not reason and d.get("nl_config_correct") is True:
                    reason = "nl_config_correct (no detail reason)"
            else:
                score = 0.0
                reason = "no evaluation detail for this case_id"
            results.append(EvaluationResult(
                data_id=case_id,
                metric_name=metric_name,
                score=score,
                reason=reason,
            ))
        return results

    @staticmethod
    def _read_details(details_path: Path) -> dict[str, dict]:
        if not details_path.is_file():
            return {}
        out: dict[str, dict] = {}
        with details_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    cid = rec.get("case_id") or rec.get("data_id")
                    if cid is not None:
                        out[str(cid)] = rec
        return out
