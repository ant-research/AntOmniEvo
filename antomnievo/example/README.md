# Examples

Each example demonstrates an end-to-end antomnievoimization scenario using `antomnievo`. To run any example:

```bash
python -m antomnievo.example.<module_path>
# e.g. python -m antomnievo.example.rag.agentic_rag
```

## Agentic RAG (`rag/agentic_rag.py`)

Optimizes a ReAct agent that answers multi-hop questions by iteratively searching a knowledge base.

| Component | Implementation | Description |
|-----------|---------------|-------------|
| System | `ReactAgentSystem` | LLM agent with tool-calling (search, lookup) |
| Evaluator | `AtomicFactEvaluator` | Decomposes answers into atomic facts and checks each |
| Dataset | MuSiQue | Multi-hop QA requiring 2-4 reasoning steps |
| Proposer | `ClaudeCodeProposer` | Evolves system prompt and skill tunable artifacts |
| EA | `ParetoFrontierEvolutionAlgorithm` | Pareto dominance + top-N truncation |

**Goal**: Maximize factual correctness on complex, multi-hop questions.

## Text2SQL — BirdTest (`text2sql/birdtest_text2sql.py`)

Optimizes a PI coding agent that converts natural language questions into SQL, evaluated against the BIRD benchmark.

| Component | Implementation | Description |
|-----------|---------------|-------------|
| System | `BirdTestSystem` | Runs `birdtest.generate` per question via PI agent |
| Evaluator | `BirdTestEvaluator` | Execution accuracy (EX) + VES scoring |
| Dataset | BIRD (sampled train/val split) | Real-world databases with knowledge hints |
| Proposer | `PiCodingAgentProposer` | Evolves skill (SKILL.md, references, scripts) + extensions |
| EA | `ParetoFrontierEvolutionAlgorithm` | Pareto dominance + top-N truncation |

**Goal**: Evolve the NL2SQL skill and runtime extensions to maximize execution accuracy across diverse database schemas.

**Artifact structure**: `skill/` (SKILL.md, references, examples, scripts) + `extensions/` (TypeScript PI agent hooks that enforce hard constraints at runtime).

## Text2SQL — Dataphin (`text2sql/dp_text2sql.py`)

Optimizes a Text2SQL agent for Dataphin's Harbor-based NL2SQL runtime.

| Component | Implementation | Description |
|-----------|---------------|-------------|
| System | `DPText2SQLSystem` | Wraps Harbor-based NL2SQL runtime |
| Evaluator | `DPText2SQLEvaluator` | Harbor evaluation module (generated SQL vs ground-truth) |
| Dataset | Harbor tasks (train/val split) | Dataphin production scenarios |
| Proposer | `PiCodingAgentProposer` | Evolves agent tunable artifacts |
| EA | `ParetoFrontierEvolutionAlgorithm` | Pareto dominance + top-N truncation |

**Goal**: Evolve the NL2SQL agent tunable artifacts to maximize query correctness on Dataphin production workloads.

## Context Strategy — Low-code Agent (`ctxopt/ctxopt.py`)

Optimizes a low-code agent's context-compression policy (two tunables in `policy.json`) against LongBench context cases. See `docs/ctxopt-tuning-manual.md` for the full debugging/tuning manual.

| Component | Implementation | Description |
|-----------|---------------|-------------|
| System | `ContextOptSystem` | syncs policy to a draft (sync_compress_config.py), then rolls out via generate.py |
| Evaluator | `ContextOptEvaluator` | accuracy × cost weighted score via evaluate.py |
| Dataset | LongBench (train/val split) | 186 train / 63 val cases; bulky case bodies stay on disk (loaded via `--cases`) |
| Proposer | `PiCodingAgentProposer` | Mutates `policy.json` (compress_threshold + compress_instruction) |
| EA | `ParetoFrontierEvolutionAlgorithm` | Pareto dominance + top-N truncation |

**Goal**: Find the (threshold, instruction) pair that keeps answers accurate while minimizing input+output tokens.

### MAP-Elites variant (`ctxopt/ctxopt_map_elites.py`)

Quality-diversity archive over a single behavior descriptor: `eval.cost_yuan` — the price formula's output, the rollout's real monetary cost (input ¥10/M, cache-hit ¥1/M, output ¥50/M) in 3 spend bands — with `weighted_score` as within-cell fitness. Preserves diverse low-spend strategies instead of collapsing onto one point of the accuracy-cost trade-off. Note: bins use `scale="log"` (`log1p` min-max), but over the rollout's O(¥1–3) range `log1p` is near-linear — read them as roughly equal-width price bands; revisit the descriptor scale when full-budget runs widen the spend range. (README also says "(threshold, instruction) pair" above — the tunable surface is now the full six-key policy, see `ctxopt-tuning-manual.md` §1.)

