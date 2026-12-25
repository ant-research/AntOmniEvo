"""Claude Code PreToolUse guard; a best-effort counterpart to Pi extensions.

This guards visible tool inputs, not arbitrary code execution. Filesystem
layout, permissions and container isolation remain the security boundary.
"""
import json
import re
import shlex
import sys

_VAL = re.compile(r"val_system_run")
_VAL_GLOB = re.compile(
    r"(^|[^A-Za-z0-9_])(((v[*?])|([*?]{1,2}al)|(\*+))[^'\"\s]*_system_run"
    r"|(v[*?]{1,5})(/|[\"'\s]|$))"
)
_CHANGELOG = re.compile(r"changelog\.jsonl")
_READ_TOOLS = {"Read", "Grep", "Glob"}
_READ_COMMANDS = {"cat", "head", "tail", "wc"}


def _simple_command(command: str) -> bool:
    """Permit a single append-changelog call or simple non-writing read.

    The only special shell construct accepted is the quoted heredoc from
    the project's append-changelog instructions. Do not interpret shell
    programs; ambiguous references to the changelog are refused.
    """
    command = command.replace("\\\n", "")
    lines = command.splitlines()
    if not lines:
        return False
    first = lines[0]
    if "$" in first or "`" in first:
        return False
    try:
        lexer = shlex.shlex(first, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return False
    if not tokens:
        return False
    # shlex discards shell quoting, so err on the side of denial if a
    # metacharacter-only token appears in an argument.
    operators = [i for i, token in enumerate(tokens) if token and all(c in "();<>|&" for c in token)]
    if not operators:
        return len(lines) == 1 and tokens[0] in _READ_COMMANDS | {"append-changelog"}
    if tokens[0] != "append-changelog" or operators != [len(tokens) - 2] or tokens[-2] != "<<":
        return False
    # Require a literal quoted terminator: unquoted heredocs allow shell
    # expansion and command substitution inside ostensibly inert body text.
    delimiter = tokens[-1]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", delimiter):
        return False
    if not re.search(r"<<\s*(?:'" + re.escape(delimiter) + r"'|\"" + re.escape(delimiter) + r"\")\s*$", first):
        return False
    return len(lines) >= 2 and lines[-1] == delimiter and delimiter not in lines[1:-1]


def deny_reason(event: object) -> str | None:
    """Return an explanation for a denied tool call."""
    if not isinstance(event, dict):
        return "Malformed PreToolUse hook input."
    tool = event.get("tool_name")
    inputs = event.get("tool_input")
    if event.get("hook_event_name") != "PreToolUse" or not isinstance(tool, str) or not isinstance(inputs, dict):
        return "Malformed PreToolUse hook input."
    if tool == "Bash" and not isinstance(inputs.get("command"), str):
        return "Malformed Bash tool input."
    file_mutation = tool in {"Write", "Edit", "MultiEdit"}
    if file_mutation and not isinstance(inputs.get("file_path"), str):
        return "Malformed file mutation input."
    serialized = json.dumps(inputs, ensure_ascii=False)
    if _VAL.search(serialized) or _VAL_GLOB.search(serialized):
        return "Access to val_system_run is not allowed: validation data must not be used during optimization."
    # Match mutation destinations, not ordinary source/doc content mentioning
    # the changelog. This is the same distinction as Pi's write/edit guard.
    changelog_input = inputs["file_path"] if file_mutation else serialized
    if not _CHANGELOG.search(changelog_input):
        return None
    if tool in _READ_TOOLS:
        return None
    if tool == "Bash" and _simple_command(inputs["command"]):
        return None
    return "Direct writes to changelog.jsonl are not allowed. Use the append-changelog CLI instead."


def main() -> int:
    try:
        reason = deny_reason(json.load(sys.stdin))
    except (ValueError, OSError, TypeError, RecursionError):
        reason = "Malformed PreToolUse hook input."
    if reason:
        # Exit 2 blocks PreToolUse even in bypassPermissions mode, and
        # stderr is passed to the agent as the explanation.
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
