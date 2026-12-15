from antomnievo.model.tunable_artifact_schema import FileSchema, FolderSchema, TunableArtifactSchema

_CTXOPT_ARTIFACT_DIR_DESCRIPTION = """\
The artifact directory defines the agent's context-compression policy \
(format `agentbase-context-policy-v1`): a single policy.json with exactly \
two tunable knobs — `compress_threshold` and `compress_instruction`. \
Everything else is frozen; do not add, remove, or rename keys.
"""

_CTXOPT_POLICY_JSON_DESCRIPTION = """\
Required. A flat JSON object with exactly two tunable keys below. `strategy` \
is a fixed format marker and stays "compact"; all other keys are frozen. \
Do not add, remove, or rename keys:

- `compress_threshold` (float, tunable): context ratio at which compaction \
fires. Compaction costs one model call that must re-read the compressed \
span (input) and write a summary (output, billed at a much higher rate). \
Lower fires it more often — cheaper only when the re-sent history it \
eliminates outweighs the summaries it produces; also lower = fewer \
re-sends of long un-compacted context and less attention dilution, but each \
rewrite risks dropping the fact a later query needs. Higher defers those \
bills but re-sends the full history every turn and pushes heavy turns \
toward the per-invoke wall-time kill line. Weigh both directions; a case \
far under the trigger line should fire nothing.
- `compress_instruction` (string, tunable): tells the model WHAT the summary \
keeps, and is itself a cost lever: the model executes every rule on every \
firing, so instruction complexity converts ~1:1 into summary length, and a \
long summary both bills as output and re-enters context as re-billed input. \
Prefer a handful of short, structure-level rules over enumerations; include \
an explicit bound on summary size relative to the span it replaces. When a \
fidelity failure needs more preservation than a short instruction can \
deliver, prefer raising the threshold over writing longer.
- Post-fire stability is mandatory: after a firing the shrunken context \
must land clearly below the trigger ratio again. A summary so large that \
the context stays above the fire line causes re-firing loops — one runaway \
case then multiplies a single case's cost several-fold, and small tuning \
sets do not reliably sample such tail events. Size rules are not style \
preferences; they keep per-firing cost finite and stable as cases get longer.
- The knobs couple: a lower threshold fires more often, so it needs terser \
summaries (firing count x per-firing size compounds); a higher threshold \
re-sends untouched history every turn but tolerates a richer per-firing \
rewrite. Judge a candidate as threshold x summary-size, not two independent \
choices.

When to turn which knob: a timing failure (never fired / fired too often /
too costly) belongs to the threshold; a content failure (a fact the answer \
needed was absent from a summary that did fire) belongs to the instruction. \
A cost that explodes on the few longest cases (not on the average case) \
names a summary-size failure, not a timing one — bound the summary, do not \
move the threshold. \
Attribution caveat: on a small (~40-60 case, zero-one-scored) tuning set, \
±1-2 case swings are measurement noise, and longest-case behavior is \
under-sampled by design. Do not add a rule to chase a sub-noise gain, do \
not trust a cost average that hides its worst case, and do not keep a rule \
whose only justification is one observed failure — generalize it to the \
class or drop it.

GENERALITY (for compress_instruction):
- The instruction is applied to unseen conversations across all domains. \
Write rules about information STRUCTURE — what makes a fact checkable \
(identity, value+unit, attribution, ordering, comparator, qualifier) — \
never about the content you have seen.
- FORBIDDEN: observed topics/domains, benchmark artifacts, and anything \
keyed to a guessed downstream question type ("a later X question"). \
A good summary survives questions it was not written for.
- FORBIDDEN: harness choreography — sessions, batches, acknowledgements, \
"pending question" state, what the conversation should do next. \
A compaction summarizes source material only; it never converses.
- Transfer test each clause: strip every word that only applies to the \
observed runs; if the clause collapses, rewrite it one level higher or \
delete it. Fewer, broader rules win ties.
"""

CTXOPT_TUNABLE_ARTIFACT_SCHEMA: TunableArtifactSchema = FolderSchema(
    name="artifact",
    description=_CTXOPT_ARTIFACT_DIR_DESCRIPTION,
    files=[
        FileSchema(name="policy.json", description=_CTXOPT_POLICY_JSON_DESCRIPTION),
    ],
)
