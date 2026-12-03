from antomnievo.model.tunable_artifact_schema import FileSchema, FolderSchema, TunableArtifactSchema

_CTXOPT_ARTIFACT_DIR_DESCRIPTION = """\
The artifact directory defines the low-code agent's context-compression policy \
(format `agentbase-context-policy-v1`). It contains a single file, policy.json, \
with five tunable keys covering the full compression policy surface. \
The platform-side settings outside these keys are frozen (_history trimming \
is fixed at maxHistory=20 in the deployment config, far above every case's \
history length, so tuning it has no observable effect) and guaranteed by a \
registry digest, so do NOT add, remove, or rename keys."""

_CTXOPT_POLICY_JSON_DESCRIPTION = """\
Required. A flat JSON object with exactly five tunable keys:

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
compression (costlier but more faithful). It must always be declared.
- `keep_max_turn` (non-negative int, tunable): how many most-recent turns \
survive compaction verbatim (not summarized). Larger values preserve the \
tail (near the final query) at the cost of the summarized/trimmed span.
- `enable_history_turns` (false | true | non-negative int, tunable): \
deterministic whole-turn trimming applied at init, independent of the \
compression strategy. false = keep all history turns; true = cap by the \
frozen platform config; an int N = keep the most recent N turns.
- `compress_instruction` (string, tunable): the natural-language instruction \
given to the compaction model when the threshold is crossed (compact \
strategy only). It controls WHAT the compressed summary keeps. Good \
instructions name CLASSES of information to preserve verbatim: numbers, \
quantities, named entities, dates, decisions, key claims, and exact option \
letters/values when present.

Field-work as a system:
- `strategy` picks the mechanism; `compress_threshold` times it; \
`keep_max_turn`/`enable_history_turns` decide what the \
mechanism can even see; `compress_instruction` shapes the output. A \
candidate may adjust any subset — judge changes as a coherent combination, \
not in isolation.

Constraints:
- Keep the file valid, flat JSON with exactly these five keys in any order.
- Never touch or add other keys — generate.py freezes the artifact via a \
registry digest and rejects unexpected mutations.
- The fields work as a system: an aggressive threshold needs keep_max_turn \
and an instruction that preserves whatever the downstream evaluation checks \
(numbers, option letters, facts needed by the query).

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
