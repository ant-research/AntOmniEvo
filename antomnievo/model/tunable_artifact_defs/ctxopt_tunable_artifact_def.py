from antomnievo.model.tunable_artifact_schema import FileSchema, FolderSchema, TunableArtifactSchema

_CTXOPT_ARTIFACT_DIR_DESCRIPTION = """\
The artifact directory defines the low-code agent's context-compression policy \
(format `agentbase-context-policy-v1`)."""\

_CTXOPT_POLICY_JSON_DESCRIPTION = """\
Required. A flat JSON object with exactly two keys:

- `compress_threshold` (float, tunable): the context-compression trigger \
threshold, in (0, 1]. Read back and verified byte-exactly, so it must always \
be present. Lower values trigger compression earlier (more compaction, fewer \
input tokens, higher risk of losing facts); higher values defer compression \
(fewer compaction calls, more input tokens, higher cost). \
- `compress_instruction` (string, tunable): the natural-language instruction \
given to the compaction model when the threshold is crossed. It controls WHAT \
the compressed summary keeps. Good instructions name CLASSES of information \
to preserve verbatim: numbers, quantities, named entities, dates, decisions, \
arguments' key claims, and the exact option letters/values when present. \

Constraints:
- Keep the file valid, flat JSON with exactly these two keys in any order. \
- Never touch or add other keys . \
- The two fields work as a pair: an aggressive threshold needs an instruction \
that preserves whatever the downstream evaluation checks.
- GENERALITY: the instruction is applied to unseen cases spanning many \
domains (law, finance, code, multi-document QA, ...). Extract the underlying \
CLASS of mistakes — never tailor to the failures you observed. Instructions \
mentioning specific topics, tasks, or case content (e.g. a domain you saw in \
a failing run: "stock prices", "legal articles", one benchmark question) are \
forbidden; phrase requirements so they would equally help a case you have \
never seen. When in doubt, drop the mention, keep the abstract rule."""


CTXOPT_TUNABLE_ARTIFACT_SCHEMA: TunableArtifactSchema = FolderSchema(
    name="artifact",
    description=_CTXOPT_ARTIFACT_DIR_DESCRIPTION,
    files=[
        FileSchema(name="policy.json", description=_CTXOPT_POLICY_JSON_DESCRIPTION),
    ],
)
