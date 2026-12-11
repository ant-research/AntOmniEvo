from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import subprocess
from pathlib import Path
from typing import Any

from antomnievo.common.utils.trajectory_parser import parse_eddy_trajectory
from antomnievo.interface.data_inst import DataInst
from antomnievo.interface.system import System
from antomnievo.model.candidate_data import CandidateMeta
from antomnievo.model.rollout_result import RolloutResult
from antomnievo.model.system_result import SystemResult
from antomnievo.model.trajectory import Span, Trajectory

logger = logging.getLogger(__name__)

# Shell env 里可能残留旧凭证并覆盖 --env-file(业务仓 _load_env_file 是 setdefault,
# shell 优先)—— 传了 env_file 就把 env_file 里定义的所有 key 从子进程 env 里剔除,
# 让 --env-file 成为这些 key 的唯一来源。
_CREDENTIAL_ENV_KEYS = ("IAM_TOKEN", "THETA_API_KEY")


_ADCONFIG_SYSTEM_DESCRIPTION = """\
Ad-Config Change Agent System (eddy): NL config-change request → structured
config edit, replayed offline against a fixed baseline (config base_config_version
+ source-code revision), stopping at a human-in-the-loop (HITL) gate before release.

Input: `input.user_request` + `input.extra_context` (replay baselines). Gold
(`expected.artifact.changes[0]`) seeds only run-context app/env; NOT shown to the agent.

Tool flow: `record_requirement_understanding` → investigate (knowledge/source/
adconfig-MCP baseline read) → `record_evidence_proof` / `record_config_hypotheses`
→ `finalize_textproto_change_draft` → STOP at the HITL gate (`create_release_ticket`
not auto-executed → run usually ends `awaiting`).

Output (predictions.jsonl): `artifact` = `{all_change_summary, changes[0]
{config_name, app, env, base_config_version, target_type, target_config, summary}}`;
`run_status` ∈ {completed, awaiting} (HITL stop ≠ failure);
`prediction_present=False` scores 0, NOT a crash.
"""


class AdConfigSystem(System):
    """System that runs one ad-config candidate by shelling out to the business
    project's ``scripts/generate.py`` (eddy ``agent.invoke`` per case).

    Overrides ``run_batch`` to run ONE ``generate.py`` subprocess for the whole
    batch, then reads ``predictions.jsonl`` + ``trajectories.jsonl`` back and
    builds a :class:`SystemResult` per data instance.

    The candidate's tunable artifacts are loaded onto the runtime via
    ``--artifact-dir <candidate_meta.artifact_dir> --tunable <entry>...`` ("load artifact"),
    so each candidate runs as mutated tunable artifacts on the non-tunable runtime base.
    Ad-config is a write-type agent, so ``--local-sandbox-transport`` is on by
    default (maps a snapshot of the project source repo at the case's code
    revision into a writable sandbox VFS).
    """

    def __init__(
        self,
        *,
        generate_script: str,
        python_path: str,
        agent_src: str,
        tunable: list[str],
        local_source_repo: str,
        env_file: str | None = None,
        timeout: int = 1200,
        concurrency: int = 1,
        local_sandbox_transport: bool = True,
        no_install_deps: bool = True,
        extra_args: list[str] | None = None,
    ):
        """
        Args:
            generate_script: abs path to the business project's ``scripts/generate.py``.
            python_path: abs path to the business project's venv python
                (``.venv/bin/python``) — generate.py + its deps run there.
            agent_src: the runtime agent package dir passed to generate.py
                ``--agent-src`` (e.g. ``src/module_peizhiagent``).
            tunable: the agreed tunable-artifact entries (antomnievo-guidelines step 3),
                passed to generate.py as repeated ``--tunable <pkg-rel>``.
            local_source_repo: project source repo checkout for
                ``--local-source-repo`` (the case's code revision is resolved in
                it; a snapshot is exported into the local sandbox VFS).
            env_file: optional ``.env.local`` path passed via ``--env-file``
                (holds the model key + MCP identity token). ``None`` → rely on
                generate.py's default (``.env.local`` then ``.env`` relative to
                the generate.py repo root).
            timeout: per-case agent timeout (generate.py ``--timeout-seconds``).
            concurrency: case-level concurrency passed to generate.py
                (``--concurrency``); candidate-level concurrency is handled by
                the optimizer's slot semaphore, not here.
            local_sandbox_transport: pass ``--local-sandbox-transport``
                (write-type agent; default True). Set False only for a read-only
                ad-config agent that needs no writable VFS.
            no_install_deps: pass ``--no-install-deps`` — deps must be
                pre-flighted into the business venv once; this avoids per-candidate
                ``uv pip install`` write contention on the shared venv.
            extra_args: extra CLI args appended to the generate.py command.
        """
        super().__init__()
        self.generate_script = generate_script
        self.python_path = python_path
        self.agent_src = agent_src
        self.tunable = list(tunable)
        self.local_source_repo = local_source_repo
        self.env_file = env_file
        self.timeout = timeout
        self.generate_concurrency = concurrency
        self.local_sandbox_transport = local_sandbox_transport
        self.no_install_deps = no_install_deps
        self.extra_args = list(extra_args or [])

    def system_description(self) -> str:
        return _ADCONFIG_SYSTEM_DESCRIPTION

    async def _run(self, candidate_meta: CandidateMeta, data_inst: DataInst) -> SystemResult:
        # Batch-subprocess path: the optimizer calls run_batch with output_dir +
        # cases_path. Per-instance _run is intentionally unsupported.
        raise NotImplementedError(
            "AdConfigSystem runs via run_batch (one generate.py subprocess per batch). "
            "Per-instance _run is not supported — use an Optimizer subclass that threads "
            "output_dir + cases_path through run_batch."
        )

    async def run_batch(
        self,
        candidate_meta: CandidateMeta,
        data_list: list[DataInst],
        *,
        output_dir: str,
        cases_path: str,
        **kwargs,
    ) -> list[SystemResult]:
        """Run generate.py for the batch under one subprocess, then read back
        predictions + trajectories.

        The caller (an ``Optimizer`` subclass) must prepare ``cases_path``
        — a jsonl containing the FULL case rows for ``data_list`` (generate.py
        reads app/env/base_config_version from ``expected.artifact.changes``) —
        and a per-candidate ``output_dir`` (isolated per candidate per batch).
        """
        if not data_list:
            return []

        cmd = [
            self.python_path, self.generate_script,
            "--agent-src", self.agent_src,
            "--artifact-dir", candidate_meta.artifact_dir,
            "--cases", cases_path,
            "--output-dir", output_dir,
            "--concurrency", str(self.generate_concurrency),
            "--timeout-seconds", str(self.timeout),
            "--run-id", f"sys_{candidate_meta.candidate_id}",
        ]
        for ent in self.tunable:
            cmd.extend(["--tunable", ent])
        if self.local_sandbox_transport:
            cmd.extend(["--local-sandbox-transport", "--local-source-repo", self.local_source_repo])
        if self.env_file:
            cmd.extend(["--env-file", self.env_file])
        if self.no_install_deps:
            cmd.append("--no-install-deps")
        cmd.extend(self.extra_args)

        logger.info("Running ad-config generate: %s", " ".join(cmd))

        loop = asyncio.get_running_loop()
        # 超时按并发批次折算(generate 内部 semaphore 并发跑 case),不按 case 数线性放大。
        n = len(data_list)
        total_timeout = self.timeout * math.ceil(n / max(1, self.generate_concurrency)) + 600
        proc: subprocess.CompletedProcess | None = None
        try:
            proc = await loop.run_in_executor(
                None,
                lambda: subprocess.run(
                    cmd, capture_output=True, timeout=total_timeout, env=self._subprocess_env()
                ),
            )
        except subprocess.TimeoutExpired:
            logger.error("ad-config generate timed out after %ss", total_timeout)
            return [self._error_result(d, f"generate.py timeout after {total_timeout:.0f}s") for d in data_list]

        if proc.returncode != 0:
            stderr = proc.stderr.decode(errors="replace")[-2000:] if proc.stderr else ""
            logger.error("ad-config generate failed rc=%s: %s", proc.returncode, stderr)
            return [
                self._error_result(d, f"generate.py rc={proc.returncode}: {stderr[-400:]}")
                for d in data_list
            ]

        predictions = self._read_predictions(output_dir)
        trajectories = self._read_trajectories(output_dir)

        results: list[SystemResult] = []
        for data_inst in data_list:
            case_id = str(data_inst.id)
            row = predictions.get(case_id, {})
            traj = trajectories.get(case_id, {})
            results.append(self._build_system_result(case_id, row, traj))
        return results

    def _subprocess_env(self) -> dict[str, str]:
        """子进程环境:剔除 shell 中与 env_file 重复的 key(凭证 + 模型选择等),
        让 --env-file 成为这些 key 的唯一来源;env_file 未定义的 key 照常透传。"""

        env = dict(os.environ)
        for key in self._env_file_keys():
            env.pop(key, None)
        return env

    def _env_file_keys(self) -> set[str]:
        """Keys defined in env_file (``KEY=value`` lines). Unreadable/empty →
        fall back to the credential keys (previous behavior)."""

        if not self.env_file:
            return set()
        keys: set[str] = set()
        try:
            with open(self.env_file, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        keys.add(line.split("=", 1)[0].strip())
        except OSError:
            return set(_CREDENTIAL_ENV_KEYS)
        return keys or set(_CREDENTIAL_ENV_KEYS)

    def _error_result(self, data_inst: DataInst, message: str) -> SystemResult:
        """generate 子进程整体失败(rc!=0/超时)时的显式错误结果——让 proposer 能区分
        "agent 没产出" 和 "generate 进程挂了",而不是落成静默的空 prediction。"""

        case_id = str(data_inst.id)
        traj = Trajectory(
            root_span_list=[Span(name="generate_error", span_type="error", output=message)],
            metadata={"case_id": case_id},
            errors=[message],
        )
        content = json.dumps(
            {"case_id": case_id, "prediction_present": False, "run_status": "error", "error": message},
            ensure_ascii=False,
        )
        return SystemResult(trajectory=traj, output=RolloutResult(content=content))

    # ── output readers ────────────────────────────────────────────────

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict]:
        if not path.is_file():
            return []
        out: list[dict] = []
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
        return out

    def _read_predictions(self, output_dir: str) -> dict[str, dict]:
        rows = self._read_jsonl(Path(output_dir) / "predictions.jsonl")
        return {str(r.get("case_id")): r for r in rows if r.get("case_id") is not None}

    def _read_trajectories(self, output_dir: str) -> dict[str, dict]:
        rows = self._read_jsonl(Path(output_dir) / "trajectories.jsonl")
        out: dict[str, dict] = {}
        for r in rows:
            cid = r.get("case_id")
            if cid is None:
                cid = (r.get("case") or {}).get("case_id")
            if cid is not None:
                out[str(cid)] = r
        return out

    # ── SystemResult builder ───────────────────────────────────────────

    def _build_system_result(self, case_id: str, row: dict, traj: dict) -> SystemResult:
        inf = row.get("inference") or {}
        run_status = str(inf.get("run_status") or "")
        artifact = row.get("artifact")
        artifact_source = row.get("artifact_source") or {}

        final_text = self._extract_final_text(row, traj, inf)
        # prediction.py's inference_meta exposes error as error_type/error_message.
        error = None
        if inf.get("error_type") or inf.get("error_message"):
            error = {"type": inf.get("error_type"), "message": inf.get("error_message")}
        content = {
            "case_id": case_id,
            "prediction_present": bool(row.get("prediction_present")),
            "run_status": run_status,
            "final_text": final_text[:4000],
            "artifact_source": artifact_source,
            "artifact_summary": self._artifact_summary(artifact),
            "error": error,
        }
        return SystemResult(
            trajectory=self._build_trajectory(case_id, traj, run_status),
            output=RolloutResult(content=json.dumps(content, ensure_ascii=False, default=str)),
            usage=None,
        )

    @staticmethod
    def _extract_final_text(row: dict, traj: dict, inf: dict) -> str:
        for src in (traj, row, inf):
            block = src.get("output")
            if isinstance(block, dict) and block.get("final_text"):
                return str(block["final_text"])
        return str(inf.get("final_text") or "")

    @staticmethod
    def _artifact_summary(artifact: Any) -> dict | None:
        if not isinstance(artifact, dict):
            return None
        # generate.py's prediction-row artifact = {all_change_summary, changes: [...]},
        # where changes[0] carries the per-change gold-shape fields
        # (config_name / app / env / base_config_version / target_type / target_config / summary).
        changes = artifact.get("changes")
        change: dict[str, Any] = {}
        if isinstance(changes, list) and changes and isinstance(changes[0], dict):
            change = changes[0]
        elif isinstance(artifact.get("payload"), dict):
            # fallback for an older payload-wrapped shape
            change = artifact["payload"]
        target_value = change.get("target_config") or change.get("target_value") or ""
        if isinstance(target_value, str) and len(target_value) > 2000:
            target_value = target_value[:2000] + "…(truncated)"
        edit_desc = change.get("edit_descriptions")
        if not edit_desc and change.get("summary"):
            edit_desc = [change["summary"]]
        return {
            "artifact_type": artifact.get("artifact_type") or change.get("artifact_type"),
            "config_name": change.get("config_name") or change.get("field_name"),
            "app": change.get("app") or change.get("app_name"),
            "env": change.get("env"),
            "base_version": change.get("base_config_version") or change.get("base_version"),
            "target_type": change.get("target_type"),
            "edit_descriptions": edit_desc,
            "all_change_summary": artifact.get("all_change_summary"),
            "n_changes": len(changes) if isinstance(changes, list) else None,
            "target_value_head": target_value,
        }

    # ── sizes ── tune these to control run_record/file size (the trajectory
    # is serialized into the candidate store for the proposer to read)
    TOOL_OUTPUT_MAX_CHARS: int = 4000
    ROOT_OUTPUT_MAX_CHARS: int = 4000
    PRE_REASONING_MAX_CHARS: int = 300

    def _build_trajectory(self, case_id: str, traj: dict, run_status: str) -> Trajectory:
        """Build an antomnievo Trajectory from an eddy agent's trajectory row, via
        :func:`parse_eddy_trajectory`. The size thresholds are class constants on
        ``AdConfigSystem`` (``TOOL_OUTPUT_MAX_CHARS`` / ``ROOT_OUTPUT_MAX_CHARS`` /
        ``PRE_REASONING_MAX_CHARS``).
        """
        tr, _stats = parse_eddy_trajectory(
            traj,
            tool_output_max_chars=self.TOOL_OUTPUT_MAX_CHARS,
            root_output_max_chars=self.ROOT_OUTPUT_MAX_CHARS,
            pre_reasoning_max_chars=self.PRE_REASONING_MAX_CHARS,
        )
        return tr
