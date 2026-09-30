"""Tunable artifact definition for peizhiagent (the ad-config-change agent).

The tunable artifact set = the user-confirmed tunable file set (19 entries, paths relative to
`src/module_peizhiagent/`):
  agents/starter_agent.py  main prompt + agent assembly (tools/MCP/knowledge-base wiring), `agent = builder.build()`
  agents/tools/            business tools (config read/edit/artifact/ticket/retrieval, 15 files)
  agents/skills/           skill prompts (ad-search-pos SKILL.md + reference docs)
  agents/knowledge/        jsonl knowledge-base loader
  knowledge_data/<15 curated files>  evolvable knowledge-data corpus (rules/recipes/docs/change_records/
                           field_semantics(.jsonl+.md)/small md; per-file entries, see in-tree descriptions)

Non-tunable (stays in the runtime module, not part of the candidate, invisible to the proposer):
  agents/modules/, agents/workspace/, agents/utils/, config/,
  the derived index layer of knowledge_data/ (*_code.jsonl code indexes, understand-anything/ graph,
  config_field_registry.jsonl — all generated from source/upstream data by scripts; non-tunable),
  main.py / app.py / solution.py / runtime_env.py / logservice/ (platform bootstrap)

A candidate's artifact_dir layout = the package-relative path tree above; at eval time the
tunable entries are substituted back into the runtime checkout one by one (knowledge_data is
symlinked back to the source as a per-file symlink forest; replacing a tunable file only touches
the symlink, so the source data stays safe).
"""

from antomnievo.model.tunable_artifact_schema import FileSchema, FolderSchema, TunableArtifactSchema

_CONSTRAINTS = """\
Mutation constraints (the proposer must obey):
- No redundancy, no contradiction: state each rule in exactly one place; prompt sections, tool
   docstrings, and knowledge_data content must not contradict each other.

knowledge_data data-specific constraints:
- Every jsonl line must be a valid JSON object with complete fields (see each file's description
   for the format); after editing, self-check with e.g.
   `python -c "import json;[json.loads(l) for l in open(f)]"`.
- Adding knowledge = appending lines/sections; for large files (field_semantics.jsonl)
   use scripted partial edits (grep/sed/python), never rewrite the whole file.
"""

_KB_JSONL_FORMAT = (
    "jsonl line format: {\"id\": \"<unique id>\", \"content\": \"<retrieval & display text>\", "
    "\"metadata\": {\"type\":..., \"title\":..., \"source_rel_path\":..., \"heading_path\":..., "
    "\"tags\":[...], ...}}; the loader relies on metadata keys id/type/title/repo/source_rel_path/"
    "heading_path/field_name/config_key/tags for filtering and scoring — new lines must carry "
    "all of them."
)

_FIELD_SEMANTICS_FORMAT = (
    "jsonl line format: {\"type\":\"config_field_semantic\", \"repo\", \"proto_file\", \"message_path\", "
    "\"message_name\", \"message_comment\", \"field_name\", \"field_type\", \"field_number\", "
    "\"is_repeated\", \"is_map\", \"is_deprecated\", \"comment\", \"yuque_links\", "
    "\"field_category\", \"business_description\"}; tools search by repo+field_name etc. — "
    "no field may be missing."
)

_PEIZHIAGENT_ARTIFACTS_DESCRIPTION = (
    "The tunable behavior surface of the ad-config-change agent (peizhiagent).\n"
    "Agent task: given a user's config-change request (e.g. 'set a dictionary item of some common "
    "algo table to 0'), and taking the config at the given base_config_version as the sole "
    "baseline, produce correct change artifacts (artifact: {all_change_summary, "
    "changes:[{app, env, config_name, base_config_version, target_type, target_config, "
    "summary}]}).\n"
    "The directory layout mirrors relative paths under the business package "
    "src/module_peizhiagent/; at eval time the whole tree is substituted back into the runtime "
    "checkout.\n"
    + _CONSTRAINTS
)

_AGENTS_FOLDER_DESCRIPTION = (
    "Agent behavior code directory (only the 4 entries below are tunable; all sibling "
    "directories are invisible/non-tunable)."
)

_STARTER_AGENT_DESCRIPTION = (
    "Agent entry and behavior core: the main prompt (the body of behavior rules) + "
    "ReActAgentBuilder assembly (tools/modules/MCP/knowledge bases/model), ending in "
    "`agent = builder.build()`.\n"
    "The main prompt is the primary optimization target: task understanding for config changes, "
    "baseline-version discipline, tool-use strategy, and artifact-format requirements all live "
    "here. The assembly section (imports/function definitions/builder wiring) may be tweaked "
    "lightly, but wired tools/modules must not be removed and the entry variable name `agent` "
    "must not change."
)

_TOOLS_FOLDER_DESCRIPTION = (
    "Business toolset (@function_tool) — the agent's execution power. Includes: "
    "adconfig_mcp/admedia MCP tools, config_text_edit (config text editing), config_mvp, "
    "artifact (artifacts), ticket, evidence, slots, source_code, vfs_reader/vfs_artifact_store "
    "(VFS), understand_anything, weather (example), ad_search_pos_skill, config_subject_skill, "
    "constants, helpers, runtime_usage.\n"
    "Tool docstrings are the agent's main basis for choosing/using tools — as important as the "
    "main prompt. Implementations may change to fix bugs/improve performance, but any signature "
    "change must update all call sites."
)

_SKILLS_FOLDER_DESCRIPTION = (
    "Skill prompt directory (ad-search-pos: SKILL.md + references + scripts). On-demand "
    "domain playbooks that shape the agent's process and quality on the corresponding tasks."
)

_KNOWLEDGE_FOLDER_DESCRIPTION = (
    "Knowledge-base loader (LocalJsonlKnowledgeBase, jsonl.py): retrieves domain knowledge "
    "(field semantics/rules/history changes) from knowledge_data/*.jsonl. Contains only "
    "loading/retrieval code; the evolvable knowledge-data corpus lives in the artifact tree's "
    "knowledge_data/ directory."
)

_KNOWLEDGE_DATA_FOLDER_DESCRIPTION = (
    "The evolvable knowledge-data corpus (curation layer, per-file entries; only the 15 listed "
    "files are visible/tunable).\n"
    "This is the domain-knowledge source the agent draws on when answering config questions: "
    "retrieval quality directly affects config-change correctness.\n"
    "Evolution directions: supplement/correct field-semantic descriptions, distill new change "
    "rules and troubleshooting experience, fix stale docs, add tool-usage recipes.\n"
    "The sibling derived indexes (*_code.jsonl, understand-anything/, config_field_registry.jsonl) "
    "are script-generated from source and are non-tunable."
)

_AD_CONFIG_RULES_DESCRIPTION = (
    "[KB: ad_config_rules] Structured config rules (safety constraints, switch naming/placement "
    "conventions, push rules, risk levels) — the decision basis before the agent generates a "
    "config patch. " + _KB_JSONL_FORMAT
)

_AD_CONFIG_TOOL_RECIPES_DESCRIPTION = (
    "[KB: ad_config_tool_recipes] adconfigcli and platform-operation recipes; affects whether "
    "the agent picks the right commands for query/diff/parameter generation/ticket creation. "
    + _KB_JSONL_FORMAT
)

_AD_CONFIG_DOCS_DESCRIPTION = (
    "[KB: ad_config_docs] Config-platform manuals, SOPs, planning docs, AntConfig notes, DRM "
    "debugging docs, etc., as markdown chunks. " + _KB_JSONL_FORMAT
)

_CONFIG_CHANGE_RECORDS_DESCRIPTION = (
    "Historical config-change records/retrospectives (markdown). Can distill typical change "
    "patterns and pitfalls; append by topic section, keep the markdown structure."
)

_ADRTBCORE_FIELD_SEMANTICS_JSONL_DESCRIPTION = (
    "adrtbcore repo field semantics (largest, 3.9M; loaded by name by the adconfig_mcp tool and "
    "consumed directly when searching fields). " + _FIELD_SEMANTICS_FORMAT
)

_ADRTBCORE_FIELD_SEMANTICS_MD_DESCRIPTION = (
    "Human-readable version of adrtbcore field semantics; semantically consistent with the "
    "same-named .jsonl."
)

_ADEXCHANGE_FIELD_SEMANTICS_JSONL_DESCRIPTION = (
    "adexchange repo field semantics. " + _FIELD_SEMANTICS_FORMAT
)

_ADEXCHANGE_FIELD_SEMANTICS_MD_DESCRIPTION = (
    "Human-readable version of adexchange field semantics; semantically consistent with the "
    "same-named .jsonl."
)

_ADTASK_FIELD_SEMANTICS_JSONL_DESCRIPTION = (
    "adtask repo field semantics. " + _FIELD_SEMANTICS_FORMAT
)

_ADTASK_FIELD_SEMANTICS_MD_DESCRIPTION = (
    "Human-readable version of adtask field semantics; semantically consistent with the "
    "same-named .jsonl."
)

_CONFIG_FIELD_SEMANTICS_JSONL_DESCRIPTION = (
    "Cross-repo/common field semantics. " + _FIELD_SEMANTICS_FORMAT
)

_CONFIG_FIELD_SEMANTICS_MD_DESCRIPTION = (
    "Human-readable version of common field semantics; semantically consistent with the "
    "same-named .jsonl."
)

_MEDIA_SCENES_DESCRIPTION = (
    "Media-scene id mapping table (the slots/config_mvp tool docstrings reference its id column)."
)

_CONFIG_SUBJECT_KEYS_DESCRIPTION = "Config-subject key documentation."

_POSITION_TYPES_DESCRIPTION = "Ad-position type documentation."

ADCONFIG_AGENT_TUNABLE_ARTIFACT_SCHEMA: TunableArtifactSchema = FolderSchema(
    name="module_peizhiagent",
    description=_PEIZHIAGENT_ARTIFACTS_DESCRIPTION,
    files=[
        FolderSchema(
            name="agents",
            description=_AGENTS_FOLDER_DESCRIPTION,
            files=[
                FileSchema(
                    name="starter_agent.py",
                    description=_STARTER_AGENT_DESCRIPTION,
                ),
                FolderSchema(
                    name="tools",
                    description=_TOOLS_FOLDER_DESCRIPTION,
                ),
                FolderSchema(
                    name="skills",
                    description=_SKILLS_FOLDER_DESCRIPTION,
                ),
                FolderSchema(
                    name="knowledge",
                    description=_KNOWLEDGE_FOLDER_DESCRIPTION,
                ),
            ],
        ),
        FolderSchema(
            name="knowledge_data",
            description=_KNOWLEDGE_DATA_FOLDER_DESCRIPTION,
            files=[
                FileSchema(
                    name="ad_config_rules.jsonl",
                    description=_AD_CONFIG_RULES_DESCRIPTION,
                ),
                FileSchema(
                    name="ad_config_tool_recipes.jsonl",
                    description=_AD_CONFIG_TOOL_RECIPES_DESCRIPTION,
                ),
                FileSchema(
                    name="ad_config_docs.jsonl",
                    description=_AD_CONFIG_DOCS_DESCRIPTION,
                ),
                FileSchema(
                    name="config_change_records.md",
                    description=_CONFIG_CHANGE_RECORDS_DESCRIPTION,
                ),
                FileSchema(
                    name="adrtbcore_field_semantics.jsonl",
                    description=_ADRTBCORE_FIELD_SEMANTICS_JSONL_DESCRIPTION,
                ),
                FileSchema(
                    name="adrtbcore_field_semantics.md",
                    description=_ADRTBCORE_FIELD_SEMANTICS_MD_DESCRIPTION,
                ),
                FileSchema(
                    name="adexchange_field_semantics.jsonl",
                    description=_ADEXCHANGE_FIELD_SEMANTICS_JSONL_DESCRIPTION,
                ),
                FileSchema(
                    name="adexchange_field_semantics.md",
                    description=_ADEXCHANGE_FIELD_SEMANTICS_MD_DESCRIPTION,
                ),
                FileSchema(
                    name="adtask_field_semantics.jsonl",
                    description=_ADTASK_FIELD_SEMANTICS_JSONL_DESCRIPTION,
                ),
                FileSchema(
                    name="adtask_field_semantics.md",
                    description=_ADTASK_FIELD_SEMANTICS_MD_DESCRIPTION,
                ),
                FileSchema(
                    name="config_field_semantics.jsonl",
                    description=_CONFIG_FIELD_SEMANTICS_JSONL_DESCRIPTION,
                ),
                FileSchema(
                    name="config_field_semantics.md",
                    description=_CONFIG_FIELD_SEMANTICS_MD_DESCRIPTION,
                ),
                FileSchema(
                    name="media_scenes.md",
                    description=_MEDIA_SCENES_DESCRIPTION,
                ),
                FileSchema(
                    name="config_subject_keys.md",
                    description=_CONFIG_SUBJECT_KEYS_DESCRIPTION,
                ),
                FileSchema(
                    name="position_types.md",
                    description=_POSITION_TYPES_DESCRIPTION,
                ),
            ],
        ),
    ],
)
