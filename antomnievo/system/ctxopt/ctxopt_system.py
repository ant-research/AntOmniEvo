from __future__ import annotations

import asyncio
import contextlib
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone

from antomnievo.common.utils.concurrency_pool import ConcurrencyPool
from antomnievo.interface.data_inst import DataInst
from antomnievo.interface.system import System
from antomnievo.model.candidate_data import CandidateMeta
from antomnievo.model.rollout_result import RolloutResult
from antomnievo.model.system_result import SystemResult
from antomnievo.model.trajectory import Span, Trajectory
from antomnievo.model.usage_stats import UsageStats

logger = logging.getLogger(__name__)


_CTXOPT_SYSTEM_DESCRIPTION = """\
A low-code agent with context compression answering long-context cases..
"""

# Default paths into the external agentbase checkout.
_DEFAULT_AGENTBASE_ROOT = os.path.expanduser("~/work/agentbase")
_DEFAULT_AGENTBASE_PYTHON = os.path.join(_DEFAULT_AGENTBASE_ROOT, ".venv", "bin", "python")
_DEFAULT_SCRIPTS_DIR = os.path.join(
    _DEFAULT_AGENTBASE_ROOT, "evaluation", "antomnievo_context", "examples"
)
_DEFAULT_EVENT_LOG = os.path.join(
    _DEFAULT_AGENTBASE_ROOT, "logs", "agentbase", "event-digest.log"
)
_COMPACT_RESULT_EVENTS = {
    "MessagesCompactResultEvent", "PostCompactCheckEvent", "AgentBaseMessagesCompactResult",
}
_DEFAULT_DECISION_LOG = os.path.join(
    _DEFAULT_AGENTBASE_ROOT, "logs", "agentbase", "agentbase-diagnostic.log"
)
# Local-metadata-injection chain: the config snapshot captured once from the
# platform, served per-candidate by ONE resident metadata_stub.py — every
# candidate owns a synthetic version (derived from its id) under which the
# stub patches that candidate's tunable keys (the tunable-key surface is
# defined by the ctxopt artifact def) plus runtime.version into the frozen
# snapshot in memory, routing by the ant_get_meta ?version= param. This
# replaces the old sync-to-platform drafts: no lx, no cloud drafts, and
# keep_max_turn — which has no writable DSL field — becomes a real tunable
# because the patch goes through the runtime-metadata extInfo layer the
# server actually reads. Versions are per-candidate, so candidate rollouts
# run in parallel (no serialization) and each rollout's recorded
# draft_version uniquely identifies the config that ran.
_DEFAULT_SNAPSHOT = os.path.join(
    _DEFAULT_AGENTBASE_ROOT, "local", "config-snapshots", "snap-glm52-0.4.json"
)
_DEFAULT_STUB_CANDIDATES_DIR = os.path.join(
    _DEFAULT_AGENTBASE_ROOT, "local", "stub-candidates"
)
_DEFAULT_METADATA_STUB_PORT = 18958


def derive_metadata_version(candidate_id: str) -> str:
    """Synthetic ws_draft_<digits> version for a candidate, deterministic.

    The version is the durable identity of a candidate's patched config:
    rollout records, the stub's routing table and generate.py's read-back
    verification (runtime.version == draft_<digits>) all key on it. The
    digits are the decimal value of the first 15 hex chars of sha256 —
    first digit is forced nonzero to satisfy ws_draft_[1-9][0-9]*.
    """
    digest = hashlib.sha256(candidate_id.encode("utf-8")).hexdigest()[:15]
    number = int(digest, 16) or 1  # all-zero hex is impossible but stay safe
    if str(number)[0] == "0":  # unreachable for int(), documents the invariant
        number += 1
    return f"ws_draft_{number}"


def _norm_ts(value):
    """Normalize a timestamp string to an aware UTC ISO string.

    Sources mix conventions: server event rows use ISO+Z (UTC), logfmt line
    prefixes use naive local time. Naive values are interpreted in this
    machine's timezone (the server logs on the same host) and converted, so
    every span in the assembled record sorts on ONE axis. None stays None
    so callers can fall back to real timestamps only.
    """
    if not value:
        return None
    text = str(value).strip().replace(",", ".")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()  # interpret as this host's local time
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def rollout_workspace(tmp_dir: str) -> str:
    """Generate.py workspace root laid out inside the optimizer's tmp dir."""
    return os.path.join(tmp_dir, "generate")


# Mirrors agentbase's MAX_INLINE_INSTRUCTION_BYTES (8 * 1024) —
# evaluation/athomnievo_context/_policy.py hard-rejects an inline
# compress_instruction past this size with QualificationError("invalid_instruction").
# Raised 4K -> 8K (2026-12-05): reflection loops produce long structured
# instructions; 4K rejected a 4942-byte mutation whose content was sound.
_MAX_INLINE_INSTRUCTION_BYTES = 8 * 1024

# Out-of-scope keys for this study's search space: the optimizer explores
# {strategy, compress_threshold, compress_instruction} only. Proposals that
# mutate these keys are rejected pre-rollout with a generate_failure span.
_FROZEN_POLICY_KEYS: dict[str, object] = {
    "keep_max_turn": 1,
    "enable_history_turns": True,
}


def artifact_instruction_violation(artifact_dir: str) -> tuple[str, str] | None:
    """Preflight the ONE generate.py kill-switch we have seen in production:
    an inline compress_instruction whose byte length blows the 4KB cap.

    Also enforces the study's FROZEN keys: the search space is
    {strategy, compress_threshold, compress_instruction}; a proposal that
    mutates keep_max_turn / enable_history_turns is out of scope and must
    die here (scored 0 with a generate_failure span) rather than silently
    exploring a dimension the study excluded.

    Returns (reason, detail) to be surfaced in a generate_failure span, or
    None when the artifact passes. Mirrors load_artifact byte-exactly so
    preflight and rollout can never disagree.
    """
    policy_path = os.path.join(artifact_dir, "policy.json")
    try:
        with open(policy_path, encoding="utf-8") as f:
            policy = json.load(f)
    except (OSError, ValueError) as exc:
        return ("invalid_policy_json", f"policy.json unreadable: {exc}")
    for frozen_key, frozen_value in _FROZEN_POLICY_KEYS.items():
        # Absent key = agentbase runtime default, equal to the frozen value's
        # observable behavior in this dataset — tolerated. Only a key that is
        # PRESENT with a different value is an out-of-scope mutation.
        if frozen_key in policy and policy[frozen_key] != frozen_value:
            return (
                "frozen_key_mutation",
                f"{frozen_key} is FROZEN at {frozen_value!r} for this study "
                f"(proposed {policy[frozen_key]!r}); only strategy, "
                f"compress_threshold and compress_instruction are tunable. "
                f"Revert the frozen key.",
            )
    instruction = policy.get("compress_instruction")
    if isinstance(instruction, str):
        size = len(instruction.encode("utf-8"))
        if size > _MAX_INLINE_INSTRUCTION_BYTES:
            return (
                "invalid_instruction",
                f"compress_instruction is {size} bytes, exceeding the "
                f"{_MAX_INLINE_INSTRUCTION_BYTES}-byte inline cap "
                f"(agentbase MAX_INLINE_INSTRUCTION_BYTES); generate.py "
                f"load_artifact would reject this artifact before any case "
                f"runs. Shorten the instruction or move it to an "
                f"instruction_file.",
            )
    return None


def _register_candidate(candidates_dir: str, version: str, artifact_dir: str) -> None:
    """Point <version> at the candidate's artifact dir for the resident stub.

    The stub reads <candidates_dir>/<version>.json lazily per request, so this
    is the ONLY coupling between optimizer and stub: registering a candidate
    needs no stub restart, and a manifest rewrite for the same version (an
    epoch rerun of the same candidate) is idempotent — same id, same derived
    version, same artifact dir. Written tempfile+rename so the stub never
    reads a half-written manifest.
    """
    os.makedirs(candidates_dir, exist_ok=True)
    payload = json.dumps({"artifact_dir": os.path.realpath(artifact_dir)})
    fd, tmp_path = tempfile.mkstemp(dir=candidates_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp_path, os.path.join(candidates_dir, f"{version}.json"))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


class ContextOptSystem(System):
    """System that rolls out the candidate policy against LongBench cases.

    Uses the agentbase venv Python to run the external ``generate.py`` as a
    subprocess. Candidate policies never touch the platform: ONE resident
    ``metadata_stub.py`` serves the frozen config snapshot with ANY
    candidate's tunable keys patched in, routing by the per-candidate
    synthetic version (``derive_metadata_version``). Both the local
    AgentBase server (its ``platform.metadata_api.endpoint``) and
    generate.py's read-back verification consume that stub — same contract
    as the real platform, zero cloud drafts.

    TOTAL concurrency is capped across ALL candidate slots via a shared
    ConcurrencyPool (same pattern as TerminalBenchSystem): with
    num_proposals > 1 several run_batch calls are in flight, and without a
    shared budget their per-batch --concurrency numbers would simply add up
    on the single local server. MAX_TOTAL_CONCURRENCY is the empirical safe
    ceiling of that server for long-context SSE conversations. The earlier
    15/20-concurrency ReadError storms were root-caused to the server tearing
    down reused keep-alive connections mid-request; the adapter now sends
    Connection: close per turn and 20 measured 0/58 failures.
    Each run_batch reserves min(batch_concurrency, len(data), total) slots
    before launching its generate subprocess and passes the RESERVED amount
    downstream as --concurrency, so second-ranked candidate batches wait
    instead of stacking load onto the server.

    Rollout workspaces happen inside the ``tmp_dir`` threaded in by the
    optimizer, so intermediate artifacts are cleaned up automatically once
    results have been read back.
    """

    MAX_TOTAL_CONCURRENCY: int = 20  # root-caused & fixed: Connection:close per turn removes the server's
                                     # mid-request keep-alive teardown (0/58 failures at 20 vs 15-44% before)
    # A case that spent at least this much wall time and still ended
    # sse_execution_failed is treated as a server execution-cap kill:
    # rerunning it re-spends the same wall time for the same 0 score, so the
    # rerun pass skips it and lets the missing-rollout path score it 0.
    # Shorter-lived failures are infra blips and remain retriable.
    _RERUN_TIMEOUT_FLOOR_SECONDS: float = 300.0
    _RERUN_MAX_ATTEMPTS: int = 2
    _pool: ConcurrencyPool | None = None
    _pool_lock = asyncio.Lock()

    @classmethod
    def set_max_total_concurrency(cls, total: int) -> None:
        if cls._pool is not None:
            raise RuntimeError(
                "Cannot change MAX_TOTAL_CONCURRENCY after the pool has been created"
            )
        cls.MAX_TOTAL_CONCURRENCY = total

    @classmethod
    async def _get_pool(cls) -> ConcurrencyPool:
        async with cls._pool_lock:
            if cls._pool is None:
                cls._pool = ConcurrencyPool(cls.MAX_TOTAL_CONCURRENCY)
        return cls._pool

    def __init__(
        self,
        agentbase_python: str = _DEFAULT_AGENTBASE_PYTHON,
        scripts_dir: str = _DEFAULT_SCRIPTS_DIR,
        agentbase_root: str = _DEFAULT_AGENTBASE_ROOT,
        concurrency: int = 1,
        request_timeout: int = 600,
        event_log: str = _DEFAULT_EVENT_LOG,
        decision_log: str = _DEFAULT_DECISION_LOG,
        snapshot: str = _DEFAULT_SNAPSHOT,
        stub_candidates_dir: str = _DEFAULT_STUB_CANDIDATES_DIR,
        metadata_stub_port: int = _DEFAULT_METADATA_STUB_PORT,
        case_hard_timeout: int = 0,
    ):
        """Platform identity (api key file, agent code, SSE user, event log,
        cases dataset) is NOT parameterized here — generate.py and
        sync_compress_config.py carry their own deployment defaults
        (local/api-key, the verification agent code,
        local/longbench-demo/cases.d, ...) and this system passes no platform
        args on the command line, so the scripts' defaults are the single
        source of truth."""
        super().__init__(concurrency=concurrency)
        self.agentbase_python = agentbase_python
        self.scripts_dir = scripts_dir
        self.agentbase_root = agentbase_root
        self.run_batch_concurrency = concurrency
        self.request_timeout = request_timeout
        # Server-side logs, mined per session so the trajectory shows both
        # compaction DECISIONS (below/above threshold, in the diagnostic
        # log's logfmt lines) and compaction RESULTS (tokens before/after,
        # in the event digest).
        self.event_log = event_log
        self.decision_log = decision_log
        # Snapshot's frozen base identity — validated once; candidates run
        # under DERIVED versions, each also ws_draft_<digits>-shaped.
        self.snapshot = snapshot
        with open(snapshot, encoding="utf-8") as f:
            snap = json.load(f)
        self.metadata_version = snap.get("agent_version") or ""
        if not re.fullmatch(r"ws_draft_[1-9][0-9]*", self.metadata_version):
            raise ValueError(
                f"config snapshot {snapshot} lacks a valid agent_version "
                f"(got {self.metadata_version!r})"
            )
        # The resident stub reads candidate registrations from here; this
        # system is the ONLY writer (atomic manifest per candidate).
        self.stub_candidates_dir = stub_candidates_dir
        self.metadata_stub_port = metadata_stub_port
        # Per-case wall-clock watchdog passed to generate.py
        # (--case-hard-timeout). 0 = disabled; example entry points thread
        # the SCORER's time_zero_seconds here so the runtime kill line and
        # the scoring zero line can never drift apart. No hardcoded default
        # on purpose.
        self.case_hard_timeout = case_hard_timeout
        self._stub_started = False

    def system_description(self) -> str:
        return _CTXOPT_SYSTEM_DESCRIPTION

    async def _run(self, candidate_meta: CandidateMeta, data_inst: DataInst) -> SystemResult:
        """Not used — all execution goes through run_batch via subprocess."""
        raise NotImplementedError(
            "ContextOptSystem._run is not used; "
            "call run_batch instead, which uses subprocess generate.py"
        )

    async def _run_subprocess(self, cmd: list[str]) -> tuple[int, bytes, bytes, float]:
        """Run a subprocess in the agentbase repo with piped stdio."""
        t0 = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self.agentbase_root,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        return process.returncode, stdout, stderr, time.monotonic() - t0

    async def _ensure_metadata_stub(self) -> None:
        """Bring up (or attach to) the ONE resident multi-candidate stub.

        The stub is version-routing and stateless about candidates: it reads
        <stub_candidates_dir>/<version>.json manifests on demand, so it is
        started once and reused for every candidate. If a stub from a
        previous (possibly crashed) optimizer run still answers /health with
        the same snapshot and candidates dir, we attach to it — its manifest
        directory is the shared source of truth, not its process age.
        Networks of candidate rollouts then all hit this single endpoint,
        each with its own ?version=.
        """
        if self._stub_started:
            return
        # realpath (not just abspath): the stub's /health reports its
        # candidates_dir Path.resolve()-d, and on mac /tmp -> /private/tmp —
        # probe comparison must be on the same canonical form.
        candidates_dir = os.path.realpath(self.stub_candidates_dir)
        if self._probe_existing_stub(candidates_dir):
            self._stub_started = True
            return
        cmd = [
            self.agentbase_python,
            os.path.join(self.scripts_dir, "metadata_stub.py"),
            "--snapshot", self.snapshot,
            "--candidates-dir", candidates_dir,
            "--port", str(self.metadata_stub_port),
        ]
        logger.info(
            "Starting resident metadata stub :%d (snapshot=%s, candidates_dir=%s)",
            self.metadata_stub_port, os.path.basename(self.snapshot), candidates_dir,
        )
        t0 = time.monotonic()
        # Stub logs every request to stdout; collecting that on a PIPE we
        # never drain would wedge the stub once the OS pipe buffer (64KB)
        # fills — hours into a full run, every handler thread blocks inside
        # print() and the endpoint stops answering. Send it to a real log
        # file instead. The child holds its own duplicate of the descriptor
        # after exec, so the parent's copy may close as soon as spawn returns.
        stub_log_path = os.path.join(self.agentbase_root, "logs", "agentbase", "metadata-stub.log")
        os.makedirs(os.path.dirname(stub_log_path), exist_ok=True)
        with open(stub_log_path, "ab") as stub_log:
            self._stub_process = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=self.agentbase_root,
                stdout=stub_log,
                stderr=asyncio.subprocess.STDOUT,
            )
        # Wait for the HTTP server to accept connections before rollouts fire.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self._stub_process.returncode is not None:
                raise RuntimeError(
                    f"metadata_stub.py exited early (rc={self._stub_process.returncode}): "
                    f"{self._stub_log_tail(stub_log_path)}"
                )
            if self._probe_existing_stub(candidates_dir):
                break
            await asyncio.sleep(0.2)
        else:
            raise RuntimeError(
                f"metadata_stub.py did not become ready on :{self.metadata_stub_port} within 30s"
            )
        self._stub_started = True
        logger.info("Resident metadata stub ready in %.1fs", time.monotonic() - t0)

    @staticmethod
    def _stub_log_tail(path: str, limit: int = 2000) -> str:
        """Tail of the stub's log file — its startup errors surface there."""
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - limit))
                return f.read().decode("utf-8", errors="replace")
        except OSError:
            return "(no stub log)"

    def _probe_existing_stub(self, candidates_dir: str) -> bool:
        """True when a live stub on our port serves the same snapshot+dir.

        A /health answer with a DIFFERENT snapshot or candidates dir means
        some other experiment owns the endpoint — probe fails, and a fresh
        spawn attempt will surface the bind conflict as its startup error.
        """
        import urllib.error
        import urllib.request
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self.metadata_stub_port}/health", timeout=2,
            ) as resp:
                data = json.loads(resp.read().decode("utf-8")).get("data") or {}
        except Exception:
            return False
        return (
            data.get("candidates_dir") == candidates_dir
            and data.get("snapshot_id")
            and data.get("agent_code")
        )

    async def _stop_metadata_stub(self) -> None:
        proc = getattr(self, "_stub_process", None)
        try:
            if proc is not None and proc.returncode is None:
                proc.terminate()
                with contextlib.suppress(asyncio.TimeoutError, RuntimeError):
                    # Only ONE owner terminates the stub this process spawned;
                    # a reused (probed) stub has _stub_process None and is left
                    # for its owner / the next run's health probe. Its log
                    # file needs no cleanup here: the parent's descriptor
                    # closed at spawn time and the stub's own copy dies with
                    # the process.
                    await asyncio.wait_for(proc.wait(), 10)
        finally:
            self._stub_process = None

    @staticmethod
    def _build_generate_cmd(
        *,
        agentbase_python: str,
        scripts_dir: str,
        version: str,
        artifact_dir: str,
        case_id: str,
        workspace: str,
        metadata_stub_port: int,
        request_timeout: int,
        case_hard_timeout: int = 0,
    ) -> list[str]:
        """One subprocess per case. generate.py keeps single-case semantics
        (workspace == the case workspace), so giving each case its own
        sub-directory yields the uniform ``<case_id>/rollout.json`` layout
        that _read_case_result reads and evaluate.py globs — regardless of
        batch size. Cross-case parallelism comes from running these
        subprocesses concurrently, not from generate.py's internal batching."""
        cmd = [
            agentbase_python,
            os.path.join(scripts_dir, "generate.py"),
            "--version", version,
            "--artifact-dir", artifact_dir,
            "--case-id", case_id,
            "--workspace", workspace,
            "--metadata-endpoint", f"http://127.0.0.1:{metadata_stub_port}",
            "--request-timeout", str(request_timeout),
        ]
        if case_hard_timeout > 0:
            cmd += ["--case-hard-timeout", str(case_hard_timeout)]
        return cmd

    @staticmethod
    def _build_generate_batch_cmd(
        *,
        agentbase_python: str,
        scripts_dir: str,
        version: str,
        artifact_dir: str,
        case_ids: list[str],
        workspace: str,
        metadata_stub_port: int,
        request_timeout: int,
        concurrency: int,
        case_hard_timeout: int = 0,
        resume: bool = False,
    ) -> list[str]:
        """ONE generate.py subprocess for the whole batch: repeated --case-id
        puts it in batch mode, whose internal asyncio workers pull cases off
        a queue at --concurrency. Metadata/registry/binding happen ONCE per
        batch instead of once per subprocess — no cold-start burst of N
        processes racing the stub/server (the accept-backlog failures we saw
        with per-case spawning).

        `resume=True` is for the FAILED-CASE rerun pass: the workspace root
        already exists (only the failed case subdirs were removed), so
        generate.py must mkdir(exist_ok=True) and skip already-complete
        cases (--resume semantics) instead of dying on FileExistsError."""
        cmd = [
            agentbase_python,
            os.path.join(scripts_dir, "generate.py"),
            "--version", version,
            "--artifact-dir", artifact_dir,
            "--workspace", workspace,
            "--metadata-endpoint", f"http://127.0.0.1:{metadata_stub_port}",
            "--request-timeout", str(request_timeout),
            "--concurrency", str(max(1, concurrency)),
        ]
        if resume:
            cmd += ["--resume"]
        if case_hard_timeout > 0:
            cmd += ["--case-hard-timeout", str(case_hard_timeout)]
        for case_id in case_ids:
            cmd += ["--case-id", case_id]
        return cmd

    @staticmethod
    def _read_batch_statuses(workspace: str) -> dict[str, dict] | None:
        """Parse generate.py batch-mode batch.json into per-case statuses.

        Returns None when the file is absent/unparseable — the batch process
        crashed before writing it; callers fall back to a serial rerun.
        """
        path = os.path.join(workspace, "batch.json")
        try:
            with open(path, encoding="utf-8") as f:
                batch = json.load(f)
        except (OSError, ValueError):
            return None
        if not isinstance(batch, dict):
            return None
        statuses: dict[str, dict] = {}
        for rec in batch.get("cases") or []:
            if not isinstance(rec, dict) or not rec.get("case_id"):
                continue
            errors = rec.get("errors") or []
            statuses[str(rec["case_id"])] = {
                "exit": rec.get("exit"),
                "elapsed_seconds": rec.get("elapsed_seconds"),
                "errors": [str(e) for e in errors],
                "stderr_tail": "\n".join(str(e) for e in errors)[:8000] if errors else None,
            }
        return statuses

    async def run_batch(
        self,
        candidate_meta: CandidateMeta,
        data_list: list[DataInst],
        **kwargs,
    ) -> list[SystemResult]:
        """Run the candidate draft on a batch of cases via subprocess generate.py.

        Keyword args:
            tmp_dir: The optimizer's temporary directory for this rollout+
                evaluate cycle. The generate.py workspace lives at
                ``<tmp_dir>/generate``.
        """
        tmp_dir = kwargs.get("tmp_dir")
        if not tmp_dir:
            raise ValueError("tmp_dir is required for ContextOptSystem.run_batch")

        # Preflight the artifact BEFORE any rollout work: generate.py's
        # load_artifact rejects over-long inline instructions at startup
        # (MAX_INLINE_INSTRUCTION_BYTES = 4KB, agentbase _policy.py) — a
        # reflection loop that bloats its instruction past the cap kills
        # the whole batch in seconds; without this check the failure mode
        # is 10 serial reruns of the same dead load plus an eval crash.
        # Returning the reason as a SPAN puts the cause directly in the
        # trajectory the proposer analyzes — it sees "invalid_instruction:
        # 4942 bytes > 4096" instead of a mysterious zero.
        violation = artifact_instruction_violation(candidate_meta.artifact_dir)
        if violation:
            reason, detail = violation
            results = []
            for data_inst in data_list:
                results.append(SystemResult(
                    trajectory=Trajectory(
                        root_span_list=[Span(
                            name="generate_failure",
                            span_type="span",
                            input={"case_id": data_inst.id,
                                   "candidate_id": candidate_meta.candidate_id},
                            output={"generate_exit": -2,
                                    "error": reason,
                                    "detail": detail},
                        )],
                        trace_id=data_inst.id,
                    ),
                    output=RolloutResult(content=""),
                ))
            logger.error(
                "candidate %s artifact rejected pre-rollout: %s (%s) — %d cases scored 0 with a generate_failure span",
                candidate_meta.candidate_id, reason, detail, len(data_list),
            )
            return results

        # Version = config identity: this candidate's synthetic draft version,
        # under which the resident stub serves its patched snapshot. Register
        # (idempotently) then fire the generate batch — parallel candidates
        # each carry their own version, so no cross-candidate lock is needed.
        # The stub itself is NOT stopped here: it is resident and shared by
        # every candidate slot (a stale one from a crashed run is detected
        # and reused via /health, so leftover processes are harmless).
        version = derive_metadata_version(candidate_meta.candidate_id)
        await self._ensure_metadata_stub()
        _register_candidate(self.stub_candidates_dir, version, candidate_meta.artifact_dir)
        # Shared TOTAL workload cap across every candidate slot in flight:
        # reserve min(batch ask, batch size, pool total) slots before firing
        # the generate subprocess, and pass the RESERVED amount downstream as
        # --concurrency so several candidates' batches can never stack beyond
        # the server's empirical safe ceiling. Lower-ranked batches wait in
        # pool.slot() — the request never reaches an overloaded server.
        slots = min(self.run_batch_concurrency, len(data_list), self.MAX_TOTAL_CONCURRENCY)
        pool = await self._get_pool()
        async with pool.slot(slots):
            return await self._run_generate(candidate_meta, data_list, tmp_dir, version, slots)

    async def _run_generate(
        self, candidate_meta: CandidateMeta, data_list: list[DataInst],
        tmp_dir: str, version: str, batch_concurrency: int,
    ) -> list[SystemResult]:
        workspace = rollout_workspace(tmp_dir)
        case_ids = [d.id for d in data_list]

        statuses: dict[str, dict] = {}
        t0 = time.monotonic()
        if len(case_ids) > 1:
            # Fresh workspace semantics: a stale <tmp>/generate must not
            # leak completed sub-workspaces into this batch.
            shutil.rmtree(workspace, ignore_errors=True)
            cmd = self._build_generate_batch_cmd(
                agentbase_python=self.agentbase_python,
                scripts_dir=self.scripts_dir,
                version=version,
                artifact_dir=candidate_meta.artifact_dir,
                case_ids=case_ids,
                workspace=workspace,
                metadata_stub_port=self.metadata_stub_port,
                request_timeout=self.request_timeout,
                concurrency=batch_concurrency,
                case_hard_timeout=self.case_hard_timeout,
            )
            returncode, _stdout, stderr, _ = await self._run_subprocess(cmd)
            elapsed = time.monotonic() - t0
            batch_statuses = self._read_batch_statuses(workspace)
            logger.info(
                "generate.py batch finished in %.1fs (exit %d, %d cases, concurrency=%d)",
                elapsed, returncode, len(case_ids), batch_concurrency,
            )
            if batch_statuses is None:
                logger.error(
                    "generate.py batch crashed before writing batch.json (exit %d); "
                    "cases will be rerun serially. stderr: %s",
                    returncode, stderr.decode("utf-8", errors="replace")[-2000:],
                )
            else:
                statuses.update(batch_statuses)

        # Transient vs terminal failure classification drives the retry loop.
        # TERMINAL: a real server-side per-invoke kill — the case actually
        # computed (metered tokens present) long enough to hit the cap;
        # rerunning re-spends the same wall time for the same 0 score, so it
        # goes straight to the missing-rollout path. TRANSIENT: everything
        # else (connection blips, outages, never-metered hangs, crashes) —
        # retried INSIDE system so one infra window never surfaces as a
        # "measurement". A connect hang during an outage carries zero metered
        # usage and MUST be retried, not buried as an execution-cap kill.
        def _is_terminal_failure(st: dict) -> bool:
            if st.get("exit") != 2:
                return False
            errors = st.get("errors") or []
            # Timeout cases are terminal — rerunning re-spends the same wall
            # time for the same 0 score (the case cannot complete under the
            # current policy/upstream latency, so retrying only burns more
            # wall time and tokens). Only transient failures (connection
            # blips, outages, never-metered hangs) are retried.
            if any("case_timeout" in str(e) for e in errors):
                return True
            if "sse_execution_failed" not in errors:
                return False
            if not st.get("input_tokens"):
                return False
            return (st.get("elapsed_seconds") or 0.0) >= self._RERUN_TIMEOUT_FLOOR_SECONDS

        # dict.get: a case missing from batch.json (early crash / single-case
        # path) lands in `failed` with an empty status and is retried.
        attempts = 0
        while attempts < self._RERUN_MAX_ATTEMPTS:
            failed = [cid for cid in case_ids if statuses.get(cid, {}).get("exit") != 0]
            to_run = [cid for cid in failed if not _is_terminal_failure(statuses.get(cid, {}))]
            if not to_run:
                break
            attempts += 1
            # Retry at the ORIGINAL batch concurrency: the failures are
            # transient anomalies, not server load — throttling them only
            # stretches an outage's tail (the four-batch-magnitude windows
            # we saw were healed by time, not by politeness).
            rerun_concurrency = max(1, batch_concurrency)
            logger.warning(
                "(re)run attempt %d/%d: %d case(s) as one batch (concurrency=%d, statuses=%s)",
                attempts, self._RERUN_MAX_ATTEMPTS, len(to_run), rerun_concurrency,
                {cid: statuses.get(cid, {}).get("exit") for cid in to_run},
            )
            batch_path = os.path.join(workspace, "batch.json")
            batch_mtime_before = os.path.getmtime(batch_path) if os.path.exists(batch_path) else None
            for case_id in to_run:
                shutil.rmtree(os.path.join(workspace, case_id), ignore_errors=True)
            cmd = self._build_generate_batch_cmd(
                agentbase_python=self.agentbase_python,
                scripts_dir=self.scripts_dir,
                version=version,
                artifact_dir=candidate_meta.artifact_dir,
                case_ids=to_run,
                workspace=workspace,
                metadata_stub_port=self.metadata_stub_port,
                request_timeout=self.request_timeout,
                concurrency=rerun_concurrency,
                case_hard_timeout=self.case_hard_timeout,
                resume=True,
            )
            rc, _out, err, _ = await self._run_subprocess(cmd)
            stderr_tail = err.decode("utf-8", errors="replace")[-8000:] or None
            # Freshness gate: trust batch.json only if the rerun actually
            # (re)wrote it. A rerun that crashes early leaves the FIRST
            # batch's batch.json on disk, which would otherwise be misread
            # as the rerun's own results.
            batch_mtime_after = os.path.getmtime(batch_path) if os.path.exists(batch_path) else None
            fresh = (
                batch_mtime_after is not None
                and (batch_mtime_before is None or batch_mtime_after > batch_mtime_before)
            )
            if fresh:
                rerun_statuses = self._read_batch_statuses(workspace)
                statuses.update(
                    {cid: s for cid, s in (rerun_statuses or {}).items() if cid in to_run}
                )
                still_failed = [
                    cid for cid in to_run if statuses.get(cid, {}).get("exit") != 0
                ]
                if still_failed:
                    logger.error(
                        "(re)run batch finished with %d case(s) still failing (batch exit=%d); "
                        "stderr_tail: %s", len(still_failed), rc, stderr_tail,
                    )
                    for cid in still_failed:
                        st = statuses.get(cid) or {}
                        st["stderr_tail"] = (
                            (st.get("stderr_tail") or "") + "\n[rerun stderr]\n" + (stderr_tail or "")
                        )[:8000]
                        statuses[cid] = st
            else:
                # Rerun crashed before writing batch.json — keep the first
                # batch's statuses (already nonzero) and attach the crash
                # stderr so the failure is attributable downstream.
                logger.error(
                    "(re)run batch crashed before refreshing batch.json (exit %d); "
                    "stderr: %s", rc, stderr_tail,
                )
                for case_id in to_run:
                    st = statuses.get(case_id) or {"exit": rc}
                    st["stderr_tail"] = ((st.get("stderr_tail") or "") + "\n[rerun crash]\n" + (stderr_tail or ""))[:8000]
                    statuses[case_id] = st
        dead_timeouts = [
            cid for cid in case_ids if _is_terminal_failure(statuses.get(cid, {}))
        ]
        if dead_timeouts:
            logger.warning(
                "skipping rerun for %d case(s) lost to the server execution cap "
                "(score 0, no retry): %s",
                len(dead_timeouts), dead_timeouts,
            )
        logger.info(
            "generate.py completed in %.1fs for candidate %s (%d cases, batch_concurrency=%d, batch_reruns=%d, timeout_dead=%d)",
            time.monotonic() - t0, candidate_meta.candidate_id, len(data_list),
            batch_concurrency, attempts, len(dead_timeouts),
        )

        # Assemble SystemResults from the rollout.json files generate.py wrote.
        results: list[SystemResult] = []
        for data_inst in data_list:
            case_dir = os.path.join(workspace, data_inst.id)
            status = statuses.get(data_inst.id, {})
            results.append(self._read_case_result(
                case_dir, data_inst.id,
                draft_version=version,
                generate_exit=status.get("exit"),
                generate_stderr_tail=status.get("stderr_tail"),
            ))
        failed = [r.output.content == "" for r in results]
        if any(failed):
            logger.warning(
                "Missing/empty rollouts for %d/%d cases (candidate=%s, workspace=%s)",
                sum(failed), len(data_list), candidate_meta.candidate_id, workspace,
            )
        return results

    @staticmethod
    def _log_family(path: str) -> list[str]:
        """A log file and its rotated siblings (.1, .2, ...), oldest first.

        The server rotates these logs mid-run; a case's compaction events can
        already live in a rotated file by the time we read. Session ids are
        single-use UUIDs, so including older generations cannot mix in other
        rollouts' data — it only widens the scan.
        """
        if not path:
            return []
        def _gen(path_str: str) -> int:
            suffix = os.path.splitext(path_str)[1].lstrip(".")
            return int(suffix) if suffix.isdigit() else -1

        rotated = sorted(
            (
                p for p in glob.glob(path + ".*")
                if os.path.isfile(p) and _gen(p) >= 0  # .N only; skip .gz archives
            ),
            key=_gen, reverse=True,  # highest .N is the oldest generation
        )
        current = [path] if os.path.isfile(path) else []
        return rotated + current  # oldest generation first, live file last

    def _read_compact_decisions(self, session_id: str | None) -> list[dict]:
        """`event=should_compact_decision` rows (logfmt) for one session.

        Fields of interest: decision, reason, threshold, token count,
        context window — the boundary walk that shows at which request the
        ratio crossed the threshold and which requests were rejected.
        Skipped rows (decision=False) are kept: their reason explains the
        no-op turns.
        """
        paths = self._log_family(self.decision_log)
        if not session_id or not paths:
            return []
        keys = ("decision", "reason", "threshold", "compact_local_token_count",
                "context_window", "compact_token_ratio", "trace_id")
        decisions: list[dict] = []
        try:
            for log_path in paths:  # rotated generations oldest-first, live file last
                with open(log_path, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if "should_compact_decision" not in line or session_id not in line:
                            continue
                        m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})", line)
                        fields = {}
                        for token in line.split():
                            if "=" in token:
                                key, _, value = token.partition("=")
                                if key in keys:
                                    fields[key] = value.strip("'\"")
                        if fields:
                            for numeric in ("threshold", "compact_local_token_count",
                                            "context_window", "compact_token_ratio"):
                                with contextlib.suppress(KeyError, ValueError, TypeError):
                                    fields[numeric] = float(fields[numeric])
                            if m:
                                # logfmt prefix = the decision's wall clock
                                fields["ts"] = m.group(1).replace(",", ".")
                            decisions.append(fields)
        except OSError as exc:
            logger.warning("Cannot read decision log %s: %s", self.decision_log, exc)
        return decisions

    def _read_compaction_summaries(self, session_id: str | None) -> list[dict]:
        """The compaction LLM call's own input and output texts.

        The concluding `react/compact` ModelCallStart/End events in the
        event digest carry exactly what we could never see before:
        - Start: the summarizer's prompt (what was fed, incl. the
          compress_instruction applied);
        - End: the assistant response — the ACTUAL compressed summary text.
        Order follows the log; summaries zip onto the compact-result spans.
        """
        if not session_id:
            return []
        out: list[dict] = []
        try:
            for log_path in self._log_family(self.event_log):
                with open(log_path, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if "ModelCall" not in line or session_id not in line:
                            continue
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue  # truncated-by-cap line: skip
                        kind = row.get("event_type")
                        if kind not in ("ModelCallStartEvent", "ModelCallEndEvent"):
                            continue
                        data = row.get("event_data")
                        if isinstance(data, str):
                            try:
                                data = json.loads(data)
                            except ValueError:
                                continue
                        if not isinstance(data, dict) or data.get("source") != "react/compact":
                            continue
                        if kind == "ModelCallStartEvent":
                            messages = data.get("messages") or []
                            out.append({
                                "prompt_head": (messages[0].get("content") if messages else "")[:800],
                                "text": "",
                                "start_ts": data.get("timestamp"),
                            })
                        else:
                            response = data.get("response") or {}
                            content = response.get("content")
                            if not isinstance(content, str):
                                blocks = content if isinstance(content, list) else []
                                content = "".join(
                                    b.get("text", "") for b in blocks if isinstance(b, dict)
                                )
                            if out:
                                out[-1]["text"] = content or ""
                                out[-1]["end_ts"] = data.get("timestamp")
                            else:
                                out.append({"prompt_head": "", "text": content or "",
                                            "start_ts": None, "end_ts": data.get("timestamp")})
        except OSError as exc:
            logger.warning("Cannot read compaction summaries from %s: %s", self.event_log, exc)
        return out

    def _read_compaction_events(self, session_id: str | None) -> list[dict]:
        """Compaction result rows for one session from the server event log.

        Mirrors agentbase's parse_compact_results, filtered by session_id so
        no cross-talk with other cases. Returns [] when the log is missing
        or the session is unknown — compaction spans are best-effort.
        """
        paths = self._log_family(self.event_log)
        if not session_id or not paths:
            return []
        events: list[dict] = []
        try:
            for log_path in paths:  # rotated generations oldest-first, live file last
                with open(log_path, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if "CompactResult" not in line or session_id not in line:
                            continue
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(row, dict) or row.get("event_type") not in _COMPACT_RESULT_EVENTS:
                            continue
                        if row.get("session_id") != session_id:
                            continue
                        data = row.get("event_data")
                        payload = data
                        if isinstance(data, str):
                            try:
                                payload = json.loads(data)
                            except ValueError:
                                payload = {}
                        if isinstance(payload, dict):
                            payload.setdefault("trace_id", row.get("trace_id"))
                            events.append(payload)
        except OSError as exc:
            logger.warning("Cannot read event log %s: %s", self.event_log, exc)
        return events

    def _read_case_result(
        self, case_dir: str, case_id: str, draft_version: str | None = None,
        generate_exit: int | None = None, generate_stderr_tail: str | None = None,
    ) -> SystemResult:
        """Assemble a SystemResult from one generate.py per-case workspace.

        Sources, best-first:
        - ``evidence/<hash>/trajectory.json``: the agent's REAL wire
          trajectory — one ``agenthub_request`` span per SSE request with the
          full request payload (chatInput) as input and the streamed
          response frames as output. This is what the proposer needs to see
          the model calls end to end.
        - ``rollout.json``: the summary record (final answer, token counts,
          latency, policy, errors) produced by generate.py.
        - ``evidence/<hash>/costs.json``: per-trace compact-call counts.
        """
        rollout_path = os.path.join(case_dir, "rollout.json")
        if not os.path.isfile(rollout_path):
            logger.warning("rollout.json not found for %s at %s", case_id, rollout_path)
            return SystemResult(
                trajectory=Trajectory(root_span_list=[], trace_id=case_id),
                output=RolloutResult(content=""),
            )
        with open(rollout_path, encoding="utf-8") as f:
            rollout = json.load(f)

        # Agent wire trajectory from the evidence dir (native Trajectory
        # format). If unavailable (evidence writer disabled / failed), fall
        # back to a minimal summary-only trajectory so the record still
        # carries the essentials.
        trajectory = None
        trace_to_root: dict[str, Span] = {}
        for base in sorted(glob.glob(os.path.join(case_dir, "evidence", "*"))):
            traj_path = os.path.join(base, "trajectory.json")
            if not os.path.isfile(traj_path):
                continue
            try:
                with open(traj_path, encoding="utf-8") as f:
                    wire = json.load(f)

                def _to_span(sp: dict) -> Span:
                    extras = {
                        key: _norm_ts(sp[key]) for key in ("start_time", "end_time")
                        if sp.get(key) is not None and _norm_ts(sp[key]) is not None
                    }  # normalized to UTC; explicit None would fail validation
                    return Span(
                        name=sp.get("name", ""),
                        span_type=sp.get("span_type", "span"),
                        input=sp.get("input"),
                        output=sp.get("output"),
                        children=[_to_span(ch) for ch in sp.get("children") or []],
                        metadata=sp.get("metadata") or {},
                        **extras,
                    )

                spans = [_to_span(sp) for sp in wire.get("root_span_list") or []]
                if spans:
                    trajectory = Trajectory(
                        root_span_list=spans, trace_id=wire.get("session_id") or rollout.get("session_id"),
                    )
                    # Each wire span carries its own trace_id in metadata —
                    # the join key for attaching server-side compaction
                    # events to the request during which they happened.
                    for root in spans:
                        trace = (root.metadata or {}).get("trace_id")
                        if trace:
                            trace_to_root[trace] = root
                    break
            except Exception as exc:
                logger.warning("Bad evidence trajectory %s: %s", traj_path, exc)

        # Summary span: policy under test, final answer, timing, errors —
        # the compact bookends of the run, appended after the wire spans.
        summary_span = Span(
            name="rollout_summary",
            span_type="span",
            input={
                "case_id": case_id,
                "policy": rollout.get("policy"),
                # Which platform draft this rollout ran against — the
                # candidate-to-draft map is otherwise only a process-local
                # cache and would be lost across restarts.
                "draft_version": draft_version,
            },
            output={
                "content": rollout.get("content") or "",
                "elapsed_seconds": rollout.get("elapsed_seconds"),
                "errors": rollout.get("errors") or [],
                "generate_exit": generate_exit,
            },
        )
        # A failed generate.py leaves no rollout.json at all; persist the
        # subprocess exit code + stderr tail so the record distinguishes
        # infrastructure failure from a wrong answer.
        if trajectory is None:
            trajectory = Trajectory(root_span_list=[summary_span], trace_id=rollout.get("session_id") or case_id)
        else:
            trajectory.root_span_list.append(summary_span)

        # Compaction spans: one per MessagesCompactResultEvent the server
        # logged for this session — the quantitative outcome of each
        # compression (tokens/messages before/after, why it ran). Inserted
        # before the summary span so the record reads
        # wire calls... compactions... summary. NOTE: the summary TEXT
        # itself never leaves the server; these fields are as close to
        # "what compaction produced" as the log exposes.
        # Compaction events are server-side work performed DURING one
        # agenthub_request: attach them as children of the wire span whose
        # trace_id they carry, so the trajectory reads in true call order.
        # Events whose trace is unknown fall back to root-level (before the
        # summary span) rather than being dropped.
        orphans: list[Span] = []

        def _attach(trace: str | None, span: Span) -> None:
            root = trace_to_root.get(trace or "")
            if root is not None:
                root.children.append(span)
            else:
                orphans.append(span)

        for d in self._read_compact_decisions(rollout.get("session_id")):
            decision_ts = _norm_ts(d.get("ts"))
            extras = {}
            if decision_ts:
                extras["start_time"] = extras["end_time"] = decision_ts
            _attach(d.get("trace_id"), Span(
                name="compaction_decision",
                span_type="span",
                input={"token_count": d.get("compact_local_token_count")},
                output={"decision": d.get("decision"),
                        "reason": d.get("reason"),
                        "threshold": d.get("threshold"),
                        "context_window": d.get("context_window"),
                        "token_ratio": d.get("compact_token_ratio")},
                **extras,
            ))
        # The compressed summary TEXT, in event order; zip onto the result
        # spans so each context_compaction carries both its effect (tokens
        # before/after) and the actual summary that replaced the context.
        summary_texts = self._read_compaction_summaries(rollout.get("session_id"))

        compaction_payloads = [
            c for c in self._read_compaction_events(rollout.get("session_id"))
            # Post-check / malformed rows with none of our fields surface as
            # all-null spans — keep only rows that actually carry data.
            if any(c.get(k) is not None for k in (
                "action", "reason", "token_count_before", "token_count_after",
                "message_count_before", "message_count_after",
            ))
        ]
        for i, c in enumerate(compaction_payloads):
            output = {"action": c.get("action"),
                     "reason": c.get("reason"),
                     "token_count_after": c.get("token_count_after"),
                     "message_count_after": c.get("message_count_after"),
                     "threshold": c.get("threshold"),
                     "context_window": c.get("context_window")}
            compaction_extras = {}
            if i < len(summary_texts):
                output["summary_text"] = summary_texts[i]["text"]
                output["summary_prompt_head"] = summary_texts[i]["prompt_head"]
                # Wall-clock bounds of the summarizer call, normalized to
                # UTC. The Start row is often killed by the digest's 300k
                # line cap (it embeds the full history) — fall back to the
                # same turn's decision timestamp so the span never carries a
                # fabricated "assembly time" default that would read as
                # happening after the answer.
                end_ts = _norm_ts(summary_texts[i].get("end_ts"))
                start_ts = _norm_ts(summary_texts[i].get("start_ts"))
                if not start_ts:
                    start_ts = _norm_ts(d.get("ts"))
                if start_ts and end_ts:
                    compaction_extras["start_time"] = start_ts
                    compaction_extras["end_time"] = end_ts
            _attach(c.get("trace_id"), Span(
                name="context_compaction",
                span_type="span",
                input={"token_count_before": c.get("token_count_before"),
                       "message_count_before": c.get("message_count_before")},
                output=output,
                **{k: v for k, v in compaction_extras.items() if v},
            ))
        compact_spans = orphans
        if generate_exit not in (None, 0) and generate_stderr_tail:
            compact_spans.append(Span(
                name="generate_failure",
                span_type="span",
                input={"case_id": case_id},
                output={"generate_exit": generate_exit,
                        "stderr_tail": generate_stderr_tail[-2000:]},
            ))
        trajectory.root_span_list[-1:-1] = compact_spans

        metrics: dict[str, float] = {}
        elapsed = rollout.get("elapsed_seconds")
        if elapsed is not None:
            metrics["system.latency"] = float(elapsed)
        applied = sum(1 for c in compaction_payloads if c.get("action") == "applied")
        if applied:
            metrics["system.compact_calls"] = float(applied)
        # Cache economics, surfaced for proposer analysis: input_tokens is
        # INCLUSIVE of cached tokens, so the hit ratio is cache/input. A
        # healthy stable-prefix run sits ~90%; collapse implicates
        # prefix-rewriting events (re-compaction).
        in_tok = rollout.get("input_tokens") or 0
        cache_tok = rollout.get("cache_read_input_tokens") or 0
        if in_tok:
            metrics["system.input_tokens"] = float(in_tok)
            metrics["system.cache_read_input_tokens"] = float(cache_tok)
            metrics["system.cache_hit_ratio"] = cache_tok / in_tok

        # Tokens: the fresh rollout's top-level fields (SSE usage stats);
        # usage_repaired only exists after the offline repair_usage.py pass,
        # which this pipeline does not run.
        return SystemResult(
            trajectory=trajectory,
            output=RolloutResult(content=rollout.get("content") or ""),
            usage=UsageStats(
                input_tokens=rollout.get("input_tokens") or 0,
                output_tokens=rollout.get("output_tokens") or 0,
                cache_read_input_tokens=rollout.get("cache_read_input_tokens") or 0,
            ),
            metrics=metrics,
        )
