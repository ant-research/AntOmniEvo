from __future__ import annotations

from pydantic import Field

from antomnievo.interface.data_inst import DataInst


class LongbenchDataInst(DataInst):
    """Data instance for the LongBench context cases used by ctxopt.

    Each instance represents a single LongBench case. ``id`` is the
    case id (e.g. ``lb2-66f3e473821e116aacb2fa73``) shared by the split files
    and the per-case JSON files passed to generate.py. ``query`` is the final
    user turn and ``golden_answer`` the expected answer. Only small fields are
    carried here — the bulky case body (multi-turn ``history``) stays in the
    per-case files that generate.py / evaluate.py read via ``--cases``.
    """

    required_facts: list[str] = Field(
        default_factory=list,
        description="Facts that must appear in the answer (fact-gate cases)",
    )
    forbidden_facts: list[str] = Field(
        default_factory=list,
        description="Facts that must NOT appear in the answer",
    )

