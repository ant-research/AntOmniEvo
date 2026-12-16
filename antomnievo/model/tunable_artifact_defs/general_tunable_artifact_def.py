"""General-purpose tunable-artifact schema for arbitrary file directories."""

from antomnievo.model.tunable_artifact_defs.common_descriptions import GENERAL_ARTIFACT_CONSTRAINTS
from antomnievo.model.tunable_artifact_schema import FileSchema, FolderSchema, TunableArtifactSchema

_GENERAL_ARTIFACT_DIR_DESCRIPTION = (
    """\
The artifact directory contains the system's tunable files. Preserve the \
system's runtime contract: required filenames, file formats, configuration \
keys, APIs, and fixed values must remain compatible with the system that \
loads them. Add, modify, or remove files only when that contract permits it.
"""
    + GENERAL_ARTIFACT_CONSTRAINTS
)

_GENERAL_FILE_DESCRIPTION = """\
Placeholder for any artifact file needed by the system. Keep each file \
focused on one responsibility and document its format, loading behavior, \
and relationship to other files when that information is not already \
defined by the runtime contract. Apply the directory-level generalization \
constraints to prose, configuration, scripts, and code alike.
"""

GENERAL_TUNABLE_ARTIFACT_SCHEMA: TunableArtifactSchema = FolderSchema(
    name="artifact",
    description=_GENERAL_ARTIFACT_DIR_DESCRIPTION,
    files=[
        FileSchema(name="...", description=_GENERAL_FILE_DESCRIPTION),
    ],
)
