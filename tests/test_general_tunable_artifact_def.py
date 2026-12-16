from antomnievo.model.tunable_artifact_defs.common_descriptions import GENERAL_ARTIFACT_CONSTRAINTS
from antomnievo.model.tunable_artifact_defs.ctxopt_tunable_artifact_def import (
    CTXOPT_TUNABLE_ARTIFACT_SCHEMA,
)
from antomnievo.model.tunable_artifact_defs.general_tunable_artifact_def import (
    GENERAL_TUNABLE_ARTIFACT_SCHEMA,
)
from antomnievo.model.tunable_artifact_schema import FileSchema, FolderSchema, render_tunable_artifact_schema


def test_general_schema_is_directly_usable_for_an_arbitrary_directory():
    assert isinstance(GENERAL_TUNABLE_ARTIFACT_SCHEMA, FolderSchema)
    assert GENERAL_TUNABLE_ARTIFACT_SCHEMA.name == "artifact"
    assert len(GENERAL_TUNABLE_ARTIFACT_SCHEMA.files) == 1
    assert isinstance(GENERAL_TUNABLE_ARTIFACT_SCHEMA.files[0], FileSchema)
    assert GENERAL_TUNABLE_ARTIFACT_SCHEMA.files[0].name == "..."


def test_general_schema_renders_shared_generalization_constraints_once():
    rendered = render_tunable_artifact_schema(GENERAL_TUNABLE_ARTIFACT_SCHEMA)

    assert GENERAL_ARTIFACT_CONSTRAINTS.strip() in rendered
    assert rendered.count("## Generalization and artifact hygiene") == 1
    assert "evidence -> failure class -> structural signal" in rendered
    assert "avoid changing inputs outside" in rendered
    assert "surface identity" in rendered
    assert "Distinguish runtime contracts from observed-instance data" in rendered
    assert "Global tunable parameters are not instance coupling" in rendered
    assert "mutation history in the changelog" in rendered


def test_general_schema_does_not_assume_a_scenario_layout():
    rendered = render_tunable_artifact_schema(GENERAL_TUNABLE_ARTIFACT_SCHEMA)

    for scenario_term in ("AppWorld", "TerminalBench", "Text2SQL", "pipeline.json", "SKILL.md"):
        assert scenario_term not in rendered


def test_ctxopt_composes_general_constraints_without_blocking_global_tuning():
    rendered = render_tunable_artifact_schema(CTXOPT_TUNABLE_ARTIFACT_SCHEMA)

    assert rendered.count("## Generalization and artifact hygiene") == 1
    assert "Global tunable parameters are not instance coupling" in rendered
    assert "`compress_threshold`" in rendered
    assert "harness choreography" in rendered
    assert "slide_window" not in rendered
