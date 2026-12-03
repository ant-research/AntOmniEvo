from __future__ import annotations

import asyncio
import contextlib
import glob
import json
import logging
import os
import re
import time
from datetime import datetime, timezone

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
# platform, served per-candidate by metadata_stub.py (patches the candidate's
# six tunable keys into the snapshot in memory). This replaces the old
# sync-to-platform drafts: no lx, no cloud drafts, and keep_max_turn — which
# has no writable DSL field — becomes a real tunable because the patch goes
# through the runtime-metadata extInfo layer the server actually reads.
_DEFAULT_SNAPSHOT = os.path.join(
    _DEFAULT_AGENTBASE_ROOT, "local", "config-snapshots", "snap-glm51-0.4.json"
)
_DEFAULT_METADATA_STUB_PORT = 18958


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


class ContextOptSystem(System):
    """System that rolls out the candidate policy against LongBench cases.

    Uses the agentbase venv Python to run the external ``generate.py`` as a
    subprocess. Candidate policies never touch the platform: a local
    ``metadata_stub.py`` serves the frozen config snapshot with the
    candidate's six tunable keys patched in, and both the local AgentBase
    server (its ``platform.metadata_api.endpoint``) and generate.py's
    read-back verification consume that stub — same contract as the real
    platform, zero cloud drafts.

    Rollout workspaces happen inside the ``tmp_dir`` threaded in by the
    optimizer, so intermediate artifacts are cleaned up automatically once
    results have been read back.
    """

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
        metadata_stub_port: int = _DEFAULT_METADATA_STUB_PORT,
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
        # Snapshot's frozen draft identity — the one version every rollout
        # "runs as". Read once; the stub ignores version gating.
        self.snapshot = snapshot
        with open(snapshot, encoding="utf-8") as f:
            snap = json.load(f)
        self.metadata_version = snap.get("agent_version") or ""
        if not re.fullmatch(r"ws_draft_[1-9][0-9]*", self.metadata_version):
            raise ValueError(
                f"config snapshot {snapshot} lacks a valid agent_version "
                f"(got {self.metadata_version!r})"
            )
        self.metadata_stub_port = metadata_stub_port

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

    async def _start_metadata_stub(
        self, candidate_id: str, artifact_dir: str, tmp_dir: str,
    ) -> None:
        """Serve the candidate's patched config snapshot for this batch.

        One metadata_stub.py subprocess per candidate batch, on the port the
        local AgentBase server is configured to read (its
        ``platform.metadata_api.endpoint``). No lx, no platform drafts: the
        stub patches all six tunable keys into the frozen snapshot in memory
        and serves the ant_get_meta contract — including keep_max_turn, which
        has no writable DSL field and is only tunable through this injection
        path (the server's compaction runtime reads it from the
        extInfo/contextStrategy layer the stub patches).
        """
        cmd = [
            self.agentbase_python,
            os.path.join(self.scripts_dir, "metadata_stub.py"),
            "--snapshot", self.snapshot,
            "--artifact-dir", artifact_dir,
            "--port", str(self.metadata_stub_port),
        ]
        logger.info(
            "Serving candidate %s via local metadata stub :%d (snapshot=%s, version=%s)",
            candidate_id, self.metadata_stub_port, os.path.basename(self.snapshot), self.metadata_version,
        )
        t0 = time.monotonic()
        self._stub_process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self.agentbase_root,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        # Wait for the HTTP server to accept connections before rollouts fire.
        import urllib.request
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self._stub_process.returncode is not None:
                _, stderr = await self._stub_process.communicate()
                raise RuntimeError(
                    f"metadata_stub.py exited early (rc={self._stub_process.returncode}): "
                    f"{stderr.decode('utf-8', errors='replace')[:2000]}"
                )
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.metadata_stub_port}/", timeout=1,
                ) as resp:
                    resp.read(1)
                break
            except urllib.error.HTTPError:
                break  # any HTTP answer (even 404) proves the stub is up
            except Exception:
                await asyncio.sleep(0.2)
        logger.info("Metadata stub ready in %.1fs", time.monotonic() - t0)

    async def _stop_metadata_stub(self) -> None:
        proc = getattr(self, "_stub_process", None)
        if proc is None or proc.returncode is not None:
            self._stub_process = None
            return
        proc.terminate()
        with contextlib.suppress(asyncio.TimeoutError, RuntimeError):
            # communicate() drains the pipes so the transport closes cleanly
            # (proc.wait() alone leaves them to the GC and logs
            # "Event loop is closed" noise at interpreter shutdown).
            await asyncio.wait_for(proc.communicate(), 10)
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
    ) -> list[str]:
        """One subprocess per case. generate.py keeps single-case semantics
        (workspace == the case workspace), so giving each case its own
        sub-directory yields the uniform ``<case_id>/rollout.json`` layout
        that _read_case_result reads and evaluate.py globs — regardless of
        batch size. Cross-case parallelism comes from running these
        subprocesses concurrently, not from generate.py's internal batching."""
        return [
            agentbase_python,
            os.path.join(scripts_dir, "generate.py"),
            "--version", version,
            "--artifact-dir", artifact_dir,
            "--case-id", case_id,
            "--workspace", workspace,
            "--metadata-endpoint", f"http://127.0.0.1:{metadata_stub_port}",
            "--request-timeout", str(request_timeout),
        ]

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

        await self._start_metadata_stub(candidate_meta.candidate_id, candidate_meta.artifact_dir, tmp_dir)
        try:
            return await self._run_generate(candidate_meta, data_list, tmp_dir)
        finally:
            await self._stop_metadata_stub()

    async def _run_generate(
        self, candidate_meta: CandidateMeta, data_list: list[DataInst], tmp_dir: str,
    ) -> list[SystemResult]:
        version = self.metadata_version
        workspace = rollout_workspace(tmp_dir)
        semaphore = asyncio.Semaphore(max(1, self.run_batch_concurrency))

        statuses: dict[str, dict] = {}

        async def _rollout_one(case_id: str) -> None:
            cmd = self._build_generate_cmd(
                agentbase_python=self.agentbase_python,
                scripts_dir=self.scripts_dir,
                version=version,
                artifact_dir=candidate_meta.artifact_dir,
                case_id=case_id,
                workspace=os.path.join(workspace, case_id),
                metadata_stub_port=self.metadata_stub_port,
                request_timeout=self.request_timeout,
            )
            async with semaphore:
                t0 = time.monotonic()
                returncode, stdout, stderr, _ = await self._run_subprocess(cmd)
            elapsed = time.monotonic() - t0
            statuses[case_id] = {
                "exit": returncode,
                "stderr_tail": stderr.decode("utf-8", errors="replace")[-2000:],
            }
            if returncode != 0:
                logger.error(
                    "generate.py failed for %s (exit code %d) in %.1fs:\nstdout: %s\nstderr: %s",
                    case_id, returncode, elapsed,
                    stdout.decode("utf-8", errors="replace")[:1000],
                    stderr.decode("utf-8", errors="replace")[:1000],
                )
            else:
                logger.info("generate.py: %s done in %.1fs", case_id, elapsed)

        t0 = time.monotonic()
        await asyncio.gather(*(_rollout_one(d.id) for d in data_list))
        logger.info(
            "generate.py completed in %.1fs for candidate %s (%d cases, concurrency=%d)",
            time.monotonic() - t0, candidate_meta.candidate_id, len(data_list),
            self.run_batch_concurrency,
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
