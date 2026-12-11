from antomnievo.model.tunable_artifact_schema import FileSchema, FolderSchema, TunableArtifactSchema

_CTXOPT_ARTIFACT_DIR_DESCRIPTION = """\
The artifact directory defines the low-code agent's context-compression policy \
(format `agentbase-context-policy-v1`). It contains a single file, policy.json, \
with three tunable keys covering the compression policy surface. \
The platform-side settings outside these keys are frozen and guaranteed by a \
registry digest, so do NOT add, remove, or rename keys."""

_CTXOPT_POLICY_JSON_DESCRIPTION = """\
Required. A flat JSON object with exactly three tunable keys:

- `strategy` (string, tunable): the compression strategy type. \
"compact" = the model generates a structured summary replacing old turns \
(subject to compress_instruction, costs one extra model call); \
"slide_window" = keep only the most recent messages verbatim, no summary \
model call, cheapest but blunt. Switching between these is the highest-order \
design choice: a wrong summary is worse than a truncated window, and vice \
versa an aggressive window may drop facts outright.
- `compress_threshold` (float, tunable): the trigger threshold in (0, 1] — \
context ratio (tokens/context_window) at which the strategy fires. Lower = \
compress earlier (fewer input tokens, higher fact-loss risk); higher = defer \
compression. The yuan cost of deferral is CONDITIONAL on cache behavior, \
not on compression itself: with a stable growing prompt prefix the repeated \
history is re-sent as cache-hits (¥1/M) and deferral is nearly free in \
yuan; with an unstable prefix (cache misses prefix-to-prefix) the full \
history is re-billed fresh (¥10/M) every turn and a high threshold that \
prevents firing becomes genuinely expensive. Deferral is, however, NOT \
free on wall time: every turn that runs over an un-compacted long context \
takes longer, and any single execution that exceeds the server's \
per-invoke execution cap (~400s) kills the whole case to a score of 0. \
Compressing earlier shrinks later turns; deferring pushes per-turn wall \
time toward that kill line on heavy cases. It must always be declared.
- `compress_instruction` (string, tunable): the natural-language instruction \
given to the compaction model when the threshold is crossed (compact \
strategy only). It controls WHAT the compressed summary keeps. Good \
instructions name CLASSES of information to preserve verbatim: numbers, \
quantities, named entities, dates, decisions, key claims, and exact option \
letters/values when present.

Field-work as a system:
- `strategy` picks the mechanism; `compress_threshold` times it; \
`compress_instruction` shapes the output. A candidate may adjust any subset — \
judge changes as a coherent combination, not in isolation.
- Both failure directions exist and neither is safe to ignore: compressing \
early can lose facts the answer hinges on (or, per the billing model, pay \
the one-time de-cache penalty); NEVER compressing avoids that but exposes \
the answer to attention dilution over a very long context — and its yuan \
"cheapness" holds only while the prompt prefix stays cache-stable. Do not \
let the cost model push the policy to one extreme — a high threshold \
"saved money" only says nothing fired, it does not say accuracy was \
preserved. When a failing run shows compaction never fired AND the fact was \
verbatim in context, name "context too long to reliably attend" as a \
candidate diagnosis — it is actionable (lower the threshold, or enrich \
compress_instruction so the inevitable summary keeps the right classes).
- Wall time is part of the cost: a heavier compress_instruction makes every \
fired summary slower to generate, and a case whose single execution \
exceeds the server's cap scores 0 regardless of correctness — before \
adopting a change, ask which heavy cases it pushes past the cap.

Constraints:
- Keep the file valid, flat JSON with exactly these three keys in any order.
- Never touch or add other keys — generate.py freezes the artifact via a \
registry digest and rejects unexpected mutations.
- The fields work as a system: an aggressive threshold needs an instruction \
that preserves whatever the downstream evaluation checks (numbers, option \
letters, facts needed by the query).

GENERALITY (for compress_instruction):
- The instruction is applied to unseen cases spanning many domains (law, \
finance, code, multi-document QA, ...). Extract the underlying CLASS of \
mistakes — never tailor to the failures you observed.
- FORBIDDEN: any mention of specific topics, tasks, benchmark names, or \
case content (e.g. a domain you saw in a failing run: "stock prices", \
"legal articles", one benchmark question).
- REQUIRED: phrase each rule at the abstraction level of information \
STRUCTURE, not content — what makes a fact checkable downstream (identity, \
quantity, ordering, attribution, qualification), not what the fact is about. \
Use the transfer test: strip every word that only applies to the observed \
cases; if the rule still stands, keep it; if it collapses, rewrite it one \
level higher.
- PREFER few, broadly-applicable rules over long enumerations of special \
cases: each extra narrow clause risks overfitting to the tuning distribution \
and silently degrades unseen domains."""


CTXOPT_TUNABLE_ARTIFACT_SCHEMA: TunableArtifactSchema = FolderSchema(
    name="artifact",
    description=_CTXOPT_ARTIFACT_DIR_DESCRIPTION,
    files=[
        FileSchema(name="policy.json", description=_CTXOPT_POLICY_JSON_DESCRIPTION),
    ],
)
