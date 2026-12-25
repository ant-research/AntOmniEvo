# System design

> **English** · [中文](./system-design.zh-CN.md)

## 1. One-sentence mental model

```
(trajectory, output) = System(B, x)                          # your system runs with tunable artifacts B on data x
(score, reason)      = Evaluator(output)                     # score it
B'                   = Proposer(B, runs, scores)             # a coding agent reads failures + scores, rewrites B
B_{next}             = EvolutionAlgorithm.choose(B, B', …)   # keep winners, drop losers
```

One **iteration (slot)** = pick a parent → mutate child tunable artifacts off it → roll out parent and child on one training batch → compare scores → if the child clears the bar, validate on the val set and accept. A classic "1+1 evolution with Pareto-frontier maintenance" structure.

```mermaid
flowchart TD
    Start([initial artifacts]) --> Root["create_root(initial_artifacts_dir) → root candidate baseline (val)"]
    Root --> Loop{Budget not exhausted and pool non-empty?}
    Loop -- yes --> Select["EA.select(1) → cid (state: pending → evolving)"]
    Select --> B1
    Pareto --> EndLoop{slot done}
    EndLoop --> Loop

    subgraph Evolve ["_evolve_one(cid) — one slot"]
        direction TB
        B1["roll out parent (batch) → old_scores"] --> B2["Proposer.propose → mutate child tunable artifacts"]
        B2 --> B3["roll out child (batch) → new_scores"]
        B3 --> Chk{"improvement clears bar<br/>or perfect?"}
        Chk -- yes --> Acc["accept child"]
        Chk -- "no + mara chain on" --> Reflect["reflect v1..v_k → accept best that beats original parent<br/>retire the rest"]
        Chk -- "no + mara chain off" --> Rej["retire child"]
        Acc --> Val["validate accepted child (val) → write summary → child:=pending"]
        Reflect --> Val
        Val --> Pareto["parent advances cursor + flips to pending<br/>→ EA.eliminate() (micro-pareto: Pareto + top-N)"]
        Rej --> Pareto
    end

    Loop -- no --> Best(["get_best_candidate() → best tunable artifacts + changelog"])
```

## 2. Top-level layout

```
antomnievo/
├── interface/           # abstract contracts: System / Evaluator / Proposer / EvolutionAlgorithm / CandidateStore / DataInst
├── optimizer/           # main loop Optimizer + per-scenario subclasses
├── proposer/            # Proposer impls: base + claude_code + pi_coding_agent + templates/scripts/utils
├── system/              # reference impls of systems-under-optimization: langgraph / text2sql / appworld / terminalbench
├── evaluator/           # reference Evaluator impls
├── dataset/             # reference DataInst subclasses + loaders
├── store/               # LocalCandidateStore: filesystem-backed candidate storage
├── evolution_algorithm/ # evolution algorithms: ParetoFrontierEvolutionAlgorithm, MapElitesEvolutionAlgorithm
├── model/               # pydantic models: CandidateMeta / RunAnalysis / ChangeLogEntry / Budget / tunable_artifact_schema …
└── common/              # config / theta_llm / utils / tool(rag)
visualizer/              # standalone React + Flask visualizer (separate package `ant-omnievo-visualizer`)
tasks/                   # initial tunable-artifact directories
```

## 3. Inside a slot

1. **Derive batch** (`_derive_batch`): starting at the parent's own `(epoch, dataset_index)` cursor, take `batch_size` items; tail-align and wrap to `(epoch+1, 0)` at the end. Snapshot semantics: advance even on failure.
2. **Roll out parent** (baseline) and **roll out child** (mutated), both on the same batch (so `challenge` is comparable).
3. **Challenge** (`_step_challenge_parent`): improvement = sum(new_scores) − sum(old_scores). Clears `min_improvement_per_batch` or perfect → accept; below threshold and `max_reflection_iterations ≤ 0` (mara chain off) → `retire`; below threshold with mara chain on → mara chain.
4. **Mara chain** (`_step_reflect`): `root → v0 → v1 → … → v_k`; each level's `proposer.reflect` produces a new candidate rolled out on the same batch, with early stop on clearing the threshold / perfect; accept the best chain member that beats the original parent, `retire` the rest.
5. **Validate** (`_step_validate`): an accepted child — whether accepted directly or as the mara-chain winner — is re-scored on val, `summary.json` written, flipped to `pending`.
6. **Parent advances cursor + flips to pending**; **`eliminate` runs after every slot**, keeping the population pruned.
7. **Bookkeeping**: append `iteration_records.jsonl`, update `statistics`.

Interaction inside one slot (multiple slots run concurrently without interfering):

```mermaid
sequenceDiagram
    autonumber
    participant S as Scheduler
    participant EA as EA
    participant Slot as Optimizer
    participant P as Proposer
    participant Sys as System
    participant Eval as Evaluator

    S->>EA: select one candidate
    EA-->>S: return cid evolving
    S->>Slot: evolve_one cid

    Slot->>Sys: run_batch parent batch
    Sys-->>Slot: SystemResult
    Slot->>Eval: evaluate_batch
    Eval-->>Slot: old_scores then save run

    Slot->>P: propose parent new_id
    Note over P: phase1 analyze agents in parallel<br/>phase2 mutate agent edits the tunable artifacts then appends changelog
    P-->>Slot: success

    Slot->>Sys: run_batch child batch
    Sys-->>Slot: SystemResult
    Slot->>Eval: evaluate_batch
    Eval-->>Slot: new_scores

    alt clears threshold
        Slot->>Sys: run_batch child val
        Slot->>Eval: evaluate_batch
        Eval-->>Slot: val_scores
        Note over Slot: write summary.json then child to pending
    else mara chain on
        loop for each v_k up to max
            Slot->>P: mara chain v_k
            P-->>Slot: success
            Slot->>Sys: run_batch v_k batch
        end
        opt chain winner accepted
            Slot->>Sys: run_batch winner val
            Slot->>Eval: evaluate_batch
            Eval-->>Slot: val_scores
            Note over Slot: write summary.json then winner to pending
        end
    end

    Note over Slot: parent advance cursor then parent to pending
    Slot->>EA: eliminate
    Slot-->>S: iteration record done
```

> Rollout counting: `_run_and_evaluate_wrapper` adds `len(data_list)` per call to two counters — `current_rollouts` only on the train split (parent / child / each mara-chain child; validation runs and the root baseline on the val split are excluded), bounded by `Budget.max_rollouts`; and `current_system_runs` on every split (incl. val/baseline), bounded by `Budget.max_system_runs`. The base-class wrapper centralizes both counts; subclasses override the hook `_run_and_evaluate` underneath it, so they cannot bypass either.

## 4. Candidate storage: on-disk layout and state machine

```
{workspace_dir}/
├── candidates/{candidate_id}/           # 12-hex id (uuid4().hex[:12])
│   ├── artifact/                             # the mutable tunable-artifact tree (Phase-2 agent's cwd)
│   └── data/
│       ├── meta.json                     # CandidateMeta
│       ├── summary.json                  # CandidateSummary (val scores)
│       ├── changelog.jsonl               # append-only lineage, one ChangeLogEntry per line
│       ├── system_run/{data_id}/run_{YYYYMMDD_HHMMSS}.json    # train RunRecord
│       ├── val_system_run/{data_id}/run_{timestamp}.json      # val RunRecord (proposer off-limits)
│       └── proposer_run/
│           ├── analysis/
│           │   ├── trajectory/{child_id}.json  # Phase-1 merged Trajectory
│           │   └── result/{data_id}.json       # one RunAnalysis per data_id
│           └── mutation/{child_id}.json        # Phase-2 Trajectory
└── logs/
    ├── statistics.json                   # OptimizationStatistics (overwritten in place)
    ├── iteration_records.jsonl           # one line per slot (append-only)
    └── parameters.jsonl                  # one line per optimizer launch (append-only)
```

Key `CandidateMeta` fields: `candidate_id` / `artifact_dir` / `data_dir` / `parent_id` / `children_ids` / `created_at` / `state` / `epoch` / `dataset_index` / `generation` / `reflection_depth`.

State machine: `pending` (selectable) ↔ `evolving` (occupying a slot) ↔ `unavailable` (just-created / eliminated). Changelog is append-only, child inherits parent, so lineage accumulates down the inheritance chain; resume relies on the state machine + startup recovery (`reset_evolving_to_pending` + `cleanup_unavailable` policy). No enforced transition guard; transitions are driven by the main loop.

## 5. Proposer: two-phase flow (an agent optimizing a system)

- **Phase 1 — Analyze** (`_analyze`): `find_unanalyzed_runs` finds, per `data_id`, the runs newer than that `data_id`'s own analysis; **one coding agent per `data_id` in parallel** (cwd = parent's `data_dir`), reading the tunable artifacts (read-only) + run files, producing one `RunAnalysis` (`trajectory_analysis` observations + `actions` prescriptions), then `validate-analysis` self-check. Per-`data_id` trajectories are merged and saved to `analysis/trajectory/{new_id}.json`.
- **Phase 2 — Mutate** (`_mutate`): one coding agent (cwd = child's `artifact_dir`) reads all analyses, dedups / resolves contradictions, edits files in place, with a before/after snapshot of every file's path, mtime and size (so additions, edits and deletions all count as changes); the Phase-2 trajectory is persisted **before** any error short-circuit (`trajectory.errors` non-empty → fail; no files changed → fail), then **must** run `append-changelog` to append the diff to `{new_data_dir}/changelog.jsonl`.
- **`RunAnalysis`**: `data_id` + `trajectory_analysis: list[str]` + `actions: list[ArtifactAction]` + `data_quality_issues: list[str]` (mutually exclusive with the above). `ArtifactAction` = `file` (concrete path relative to the artifact root) + `operation` (add/delete/modify) + `artifact_issue` (diagnosis) + `change` (modify uses BEFORE/AFTER) + `resolves[]` (indices into `trajectory_analysis`, must be non-empty and in range).
- **Reflection flow** (`reflect`): Phase 1 swaps in `REFLECTION_ANALYSIS_PROMPT_TEMPLATE`, pre-loading the whole chain context (chain_id_path, per-data score table with Δ columns, attributed changelog, every chain link's prior analysis for that `data_id`, chain-link run files) into the prompt, forcing the five-method diagnosis + A–I diagnosis table, preferring REMOVE/REPLACE, citing the responsible chain link in `artifact_issue`, hunting "lost wins." Phase 2 is mechanically unchanged; all chain learning lives only in the analysis JSON layer.
- **The two built-in backends** use the same phase orchestration. Pi uses extensions; Claude uses a fail-closed PreToolUse guard (Claude Code ≥2.1.295). Each Claude attempt gets a private artifact copy and changelog. Analysis also stages the requested training runs and the existing result for that data ID. A partial event stream can contribute usage but cannot publish edits. Publication requires a single successful terminal result. Analysis must pass the CLI validator and match the requested data ID. Mutations must preserve the prior changelog, append valid entries, and finish with a file list and rendered diff matching the candidate. The CLI can truncate diffs, so only the visible hunks and the file list can be checked. This is not an OS sandbox: use filesystem/container isolation for arbitrary shell access. Recoverable token usage is accumulated across attempts. If the terminal result omits usage, reported assistant-message usage is deduplicated by API message ID; terminal totals take precedence over per-message counts. Usage the CLI never reports is not estimated.

Claude retries share one initial version. Before replacing outputs, cooperating publishers acquire the candidate's `.claude-publish.lock` directory and recheck the artifact, changelog, requested training runs and target analysis. This does not lock out unrelated writers. After a crash, verify that no publisher is active and check the candidate before removing an abandoned empty lock directory. Stdout above 64 MiB prevents retry even on nonzero exit. Timeouts retain their original error. For oversized output, usage recovery reads complete events in the first and last 1 MiB only. Without terminal totals, usage in the omitted middle may be missing.

## 6. Evolution algorithms

### 6.1 `ParetoFrontierEvolutionAlgorithm`

- **`select(num)`**: select only from `pending`; compute each candidate's `max_score_count` (how many dimensions / `data_id`s it achieves the population-wide best score on) and weighted-random-sample without replacement; uniform-random when no scores exist; empty return = "no work," scheduler waits for an in-flight slot. Intuition: multi-dimension leaders first, protecting versatile candidates.
- **`eliminate()`**: both `pending` and `evolving` participate, only `pending` can be retired. Phase 1 Pareto weak-dominance pruning (A dominates B iff A ≥ B on every dimension), Phase 2 keeps top N by `(avg_score, generation, created_at)` when survivors exceed `max_candidate_num`. This combined strategy is called **micro-pareto**.

### 6.2 `MapElitesEvolutionAlgorithm` (quality-diversity)

MAP-Elites keeps one elite per **behavior niche** instead of a global Pareto front, so a lower-scoring strategy in a different cost band survives.

- **grid**: each candidate is binned along `FeatureSpec` dimensions. Default `eval.accuracy × system.latency` (3 × 3); both are behavior descriptors (decide *which* cell a candidate lands in). Fitness is always `avg_score` — the task-defined score, possibly a fusion of several metrics — and ranks candidates *within* a cell. Descriptors use raw metrics rather than the fused score, which would be collinear with a latency dimension. Accuracy uses `log1p`-free linear scaling; cost dimensions use `log1p` scaling. Adaptive ranges **track the live population**: they expand on new extremes and shrink toward the observed min/max (plus a 10% margin) on every call, so a dead outlier (e.g. a 381s candidate) cannot pin the bounds and collapse the grid into one cell. Add `system.tokens` (or any custom metric) via `FeatureSpec` when needed.
- **metrics source**: `CandidateSummary.metrics` — a generic `<source>.<name>` registry. `system.tokens` / `system.latency` are collected automatically; systems/evaluators may add custom numeric metrics without touching the EA.
- **`select(num)`**: the population IS the archive — only archive elites are selectable, all three modes sample them (exploration: cell-uniform; exploitation: uniform over elites; illumination: weighted toward under-visited cells). When every elite is `evolving`, `select()` returns `[]` and the slot waits; idling is the price of archive purity.
- **`eliminate()`**: keep each cell's top-`elite_per_cell` elites (default 2 — the second-best of a niche is archived too, giving the selection operator sub-optimal-but-different mutation starting points) and the global best; retire every other pending candidate. When `pareto_filter_elites=True` (default), cell elites are first Pareto-filtered over `score + configured descriptors`, dropping useless corners such as "high latency + low score". Never retire evolving candidates.
- **`accept_candidate(ctx)`**: the hook is used only for hard `constraints` (e.g. `system.latency <= N`): a child that breaks a budget its parent respected is rejected before paying for a val rollout. It does not widen the score gate — quality-diversity comes from `select`/`eliminate` keeping one elite per niche, not from accepting score-losing children.
- **reflection**: still score-only. MAP-Elites adds no cost guard of its own — the mara chain is the score-repair operator. If you need a hard budget, use `constraints`; if you need a custom niche guard, override `is_reflection_result_acceptable` in your own EA.

**When to use MAP-Elites**

- You care about more than score: e.g. keep a token-efficient strategy alongside the highest-scoring one.
- Scores are noisy or plateau, and cost/latency varies meaningfully between mutations.
- You want the search to cover distinct strategies instead of converging on one lineage.

**When NOT to use it**

- You only care about the highest score and cost is irrelevant — the Pareto/top-N EA is simpler and spends every slot on the frontier.
- The cost bands would all fill after a handful of candidates and stay flat; QD then adds bookkeeping without opening new niches.

**When to override the two gates**

- `accept_candidate`: override when "worth validating" is not just "beats parent on score" — QD novelty, hard budget, task-specific acceptance.
- `is_reflection_result_acceptable`: override when a score win may be undesirable because it leaves the target niche or breaks a budget. Do not override for plain score/Pareto search.

## 7. Budget and stopping

`Budget(max_iterations, max_rollouts, max_system_runs, max_tokens, max_elapsed_seconds)`: once any set limit is hit, no new slots open; in-flight slots drain. `is_exhausted` short-circuits in order iteration → rollouts → system_runs → tokens → elapsed; `current_rollouts` is bumped at the top of `_run_and_evaluate_wrapper` by `len(data_list)`, train split only (the root baseline runs on val, so it is excluded from `current_rollouts` but still counted in `current_system_runs`).

## 8. Design points, summarized

1. **The tunable artifacts are the optimization target — a directory of files** — letting "optimization" use a mature coding agent that edits files directly, not a constrained-DSL search.
2. **Not limited to agents** — any "directory of tunable artifacts + repeatable evaluation" system works (workflows / single-file algorithms alike).
3. **Two-phase separation + quality gates** — analysis structured, mutation deduped/contradiction-resolved, each with its own prompt and validation.
4. **Changelog is the source of truth for lineage** — append-only, child inherits parent, keeping an unreliable-LLM mutation loop traceable.
5. **Strict val-set isolation from the proposer** — prevents val overfitting.
6. **Checkpoint resume** — state machine + complete on-disk artifacts + startup recovery.
7. **Concurrency + single-threaded asyncio** — multiple candidates evolving concurrently; synchronous operations are already atomic, no locks.
8. **Pragmatic micro-pareto** — acknowledging pure Pareto fails under probabilistic scoring, top-N fallback + multi-dimension-leadership weighting protects versatile candidates.
9. **Cloud-storage integration** — `CandidateStore` ABC; implement a "local + transparent sync" subclass that runs locally while syncing artifacts to object storage / a DB for downstream consumption.
