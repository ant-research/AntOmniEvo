from antomnievo.model.tunable_artifact_schema import FileSchema, FolderSchema, TunableArtifactSchema

_CTXOPT_ARTIFACT_DIR_DESCRIPTION = """\
The artifact directory defines the low-code agent's context-compression policy \
(format `agentbase-context-policy-v1`). It contains a single file, policy.json, \
with three tunable keys covering the compression policy surface. \
The platform-side settings outside these keys are frozen and guaranteed by a \
registry digest, so do NOT add, remove, or rename keys.
"""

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
compression. Deferral is NOT free in yuan: every later turn re-sends the \
un-compacted history, and the cost model bills every prompt token flat at \
the input rate (¥10/M) — cache behavior is excluded from the model (it is \
run-environment luck, not a policy property), so the full forwarded volume \
is what counts. A high threshold that prevents firing pays that re-send \
bill every turn. Deferral is ALSO not free on wall time: every turn that \
runs over an un-compacted long context takes longer, and any single \
execution that exceeds the server's \
per-invoke execution cap (~400s) kills the whole case to a score of 0. \
Compressing earlier shrinks later turns; deferring pushes per-turn wall \
time toward that kill line on heavy cases. It must always be declared. \
Compaction is NOT free either — it is performed BY a model call: the \
compacting model must READ the whole history it compresses (input tokens) \
and WRITE the summary (output tokens), and output tokens bill at a \
MUCH HIGHER rate than input tokens — check the per-case cost reason \
string for the current rates before trading one for the other. A lower \
threshold fires this call more often, so on light-to-mid cases whose raw \
turns stay under the trigger line the input saving is small or zero while \
every extra firing adds a full summary-generation bill. Earlier is \
cheaper ONLY when the un-compacted history being re-sent each turn is \
larger, in billed terms, than the summaries that replace it. Weigh both \
directions per case weight, not one.
- `compress_instruction` (string, tunable): the natural-language instruction \
given to the compaction model when the threshold is crossed (compact \
strategy only). It controls WHAT the compressed summary keeps. Good \
instructions name CLASSES of information to preserve verbatim: numbers, \
quantities, named entities, dates, decisions, key claims, and exact option \
letters/values when present. \
Hard limit: the inline instruction is capped at 8192 bytes — over the cap the \
artifact fails to load and the whole batch scores 0. Keep it well under, \
short and front-loaded (a handful of rules, critical first); when a \
fidelity failure needs more preservation than a short instruction can \
deliver, raise compress_threshold (avoid the rewrite) instead of writing \
longer.

Field-work as a system:
- `strategy` picks the mechanism; `compress_threshold` times it; \
`compress_instruction` shapes the output. A candidate may adjust any subset — \
judge changes as a coherent combination, not in isolation.
- Both failure directions exist and neither is safe to ignore: compressing \
early can lose facts the answer hinges on; NEVER compressing avoids that but \
pays to re-send the full history every turn and exposes \
the answer to attention dilution over a very long context. Do not \
let the cost model push the policy to one extreme — a high threshold \
"saved money" only says nothing fired, it does not say accuracy was \
preserved. When a failing run shows compaction never fired AND the fact was \
verbatim in context, name "context too long to reliably attend" as a \
candidate diagnosis — it is actionable (lower the threshold, or enrich \
compress_instruction so the inevitable summary keeps the right classes). \
The SYMMETRIC diagnosis also exists: when a failing run shows compaction \
FIRED one or more times and cost grew while facts were lost in the \
rewrite, name "compression was triggered too often / too early for this \
case" — actionable (RAISE the threshold so light-to-mid cases never fire, \
or cap summary length in compress_instruction). A case whose context \
never approaches the trigger line should fire nothing at all; a candidate \
whose threshold pulls those cases into firing is paying summary bills for \
appearances.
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
