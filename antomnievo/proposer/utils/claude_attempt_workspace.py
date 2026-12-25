"""Stage Claude proposer output per attempt, not per retry sequence.

The agent's prompts contain absolute candidate paths as well as a cwd. Both
must point to the staged copy. This is publication isolation, not a sandbox:
an agent with arbitrary shell access could still access unrelated paths.
Only the expected phase outputs are copied back after a healthy session.
"""

import os
import re
import shutil
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from antomnievo.common.utils.fs_utils import file_written_since, snapshot_files
from antomnievo.model.candidate_data import ChangeLogEntry
from antomnievo.proposer.scripts.diff_dirs import matches_changelog
from antomnievo.proposer.scripts.validate_analysis import validate_analysis_file
from antomnievo.proposer.scripts.validate_changelog import validate_changelog_lines


def _plain_tree(root: Path) -> None:
    """Do not follow links to the live candidate or publish special files."""
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Expected a regular attempt directory")
    for directory, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(directory, name)
            if not (stat.S_ISDIR(path.lstat().st_mode) or stat.S_ISREG(path.lstat().st_mode)):
                raise ValueError("Attempt workspace contains a symlink or special file")


def _data_path(root: Path, path: str) -> Path:
    """Only stage regular inputs below the candidate's non-validation data tree."""
    relative = Path(path).absolute().relative_to(root)
    if not relative.parts or ".." in relative.parts or relative.parts[0] == "val_system_run":
        raise ValueError("Invalid attempt data path")
    if root.is_symlink() or any((root / parent).is_symlink() for parent in relative.parents):
        raise ValueError("Attempt data path contains a symlink")
    return relative


def _validate_changes(prior: bytes, proposed: bytes, artifact: Path, staged: Path) -> None:
    if not proposed.startswith(prior):
        raise ValueError("The successful attempt did not preserve the existing changelog")
    suffix = proposed[len(prior):]
    if prior and not prior.endswith(b"\n") and not suffix.startswith(b"\n"):
        raise ValueError("New changelog entries must begin on a separate line")
    if suffix and not suffix.endswith(b"\n"):
        raise ValueError("New changelog entries must end with a newline")
    # Historical entries are immutable and may predate today's schema.
    lines = [line for line in suffix.decode().split("\n") if line.strip()]
    if not lines:
        raise ValueError("Artifact edits require a new changelog entry")
    errors = validate_changelog_lines(lines)
    if errors:
        raise ValueError(f"Invalid changelog entry: {errors[0]}")
    # append-changelog compares the parent against the whole candidate each time.
    # Its last entry must still describe the final artifact, including later edits.
    entry = ChangeLogEntry.model_validate_json(lines[-1])
    if not matches_changelog(str(artifact), str(staged), entry.files_modified, entry.diff):
        raise ValueError("Changelog does not match the final artifact changes")


def file_state(path: Path) -> tuple[int, int, int, int] | None:
    if not path.exists() and not path.is_symlink():
        return None
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("Expected a regular output file")
    return st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size


def live_tree_state(root: Path) -> dict[str, tuple[int, ...]]:
    """Detect unexpected live edits, including hidden files and restored mtimes.

    This is a metadata check, not protection from arbitrary shell access.
    """
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Live artifact directory is missing or redirected")
    root_stat = root.lstat()
    state = {".": (root_stat.st_mode, root_stat.st_ino, root_stat.st_mtime_ns,
                   root_stat.st_ctime_ns, root_stat.st_size)}

    def fail(exc):
        raise exc

    for directory, dirs, files in os.walk(root, onerror=fail):
        for name in dirs + files:
            path = Path(directory, name)
            st = path.lstat()
            state[str(path.relative_to(root))] = (
                st.st_mode, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size,
            )
    return state


class PublicationGuard:
    """One version of the live inputs and destinations for an entire retry sequence."""

    def __init__(self, artifact: str, files: list[str]):
        self.artifact = Path(artifact).absolute()
        self.files = [Path(path).absolute() for path in files]
        self.baseline = self._state()

    def _state(self):
        return live_tree_state(self.artifact), [file_state(path) for path in self.files]

    def changed(self) -> bool:
        try:
            return self._state() != self.baseline
        except (OSError, ValueError):
            return True

    @contextmanager
    def commit(self) -> Iterator[None]:
        # Cooperating publishers share a stable path outside the replaced tree.
        # Fail closed on contention or a stale lock. Never steal another writer's lock.
        lock = self.artifact.parent / ".claude-publish.lock"
        try:
            lock.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise ValueError("Candidate publication lock is already held") from exc
        try:
            if self.changed():
                raise ValueError("Live candidate changed before publication")
            yield
        finally:
            lock.rmdir()


class ClaudeAttemptWorkspace:
    """One attempt's copied artifact/data trees and explicitly allowed outputs."""

    def __init__(
        self, artifact_dir: str, data_dir: str, temp_dir: str, *,
        changelog_path: str, result_path: str | None, run_files: list[str], guard: PublicationGuard,
    ):
        self.guard = guard
        self.started = time.time()
        self.artifact = Path(artifact_dir).absolute()
        self.data = Path(data_dir).absolute()
        self.temp = Path(temp_dir)
        self.staged_artifact = self.temp / "artifact"
        self.staged_data = self.temp / "data"
        _plain_tree(self.artifact)
        shutil.copytree(self.artifact, self.staged_artifact, symlinks=True)
        self.staged_data.mkdir()
        # Stage the run files listed in this prompt, not every run for every data ID.
        optional_inputs = [changelog_path]
        if result_path is not None:
            optional_inputs.append(result_path)
        for source in [*optional_inputs, *run_files]:
            relative = _data_path(self.data, source)
            target = self.staged_data / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if file_state(self.data / relative) is not None:
                shutil.copy2(self.data / relative, target, follow_symlinks=False)
                if source == changelog_path and target.stat().st_size:
                    # A historical final JSONL line may lack a terminator. Add the
                    # separator only in the private copy before the CLI appends.
                    with target.open("rb+") as log:
                        log.seek(-1, os.SEEK_END)
                        if log.read(1) != b"\n":
                            log.write(b"\n")
            elif source not in optional_inputs:
                raise ValueError(f"Missing analysis input: {relative}")
        self._artifact_before = snapshot_files(str(self.staged_artifact))
        self._mapping = {
            str(self.artifact): str(self.staged_artifact),
            str(self.data): str(self.staged_data),
            artifact_dir: str(self.staged_artifact),
            data_dir: str(self.staged_data),
        }

    def prompt(self, prompt: str) -> str:
        pattern = "|".join(re.escape(path) for path in sorted(self._mapping, key=len, reverse=True))
        return re.sub(pattern, lambda match: self._mapping[match.group()], prompt)

    def analysis_output(self, result_path: str) -> Path:
        return self.staged_data / Path(result_path).absolute().relative_to(self.data)

    def publish_analysis(self, result_path: str, before: tuple[int, int, int, int] | None, data_id: str) -> None:
        _plain_tree(self.staged_data)
        staged = self.analysis_output(result_path)
        after = file_state(staged)
        if after is None or after == before or not file_written_since(str(staged), self.started):
            raise ValueError("Analysis result file was not written by the successful attempt")
        errors = validate_analysis_file(str(staged), expected_data_id=data_id)
        if errors:
            raise ValueError(f"Invalid analysis result: {errors[0]}")
        dest = Path(result_path).absolute()
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self.guard.commit():
            os.replace(staged, dest)

    def publish_mutation(self, changelog_path: str) -> None:
        _plain_tree(self.staged_artifact)
        _plain_tree(self.staged_data)
        # A healthy response with no artifact modification is still a failed
        # mutation. In particular it must not publish a changelog-only edit.
        if snapshot_files(str(self.staged_artifact)) == self._artifact_before:
            raise ValueError("No tunable-artifact files were modified")
        changelog = Path(changelog_path).absolute()
        staged_changelog = self.staged_data / changelog.relative_to(self.data)
        prior = changelog.read_bytes() if file_state(changelog) is not None else b""
        proposed = staged_changelog.read_bytes() if file_state(staged_changelog) is not None else b""
        _validate_changes(prior, proposed, self.artifact, self.staged_artifact)
        # Keep the original until both publications have succeeded. A
        # cancelled/failed invocation never reaches here.
        with self.guard.commit():
            backup = self.temp / "previous-artifact"
            os.replace(self.artifact, backup)
            try:
                os.replace(self.staged_artifact, self.artifact)
                os.replace(staged_changelog, changelog)
            except BaseException:
                if self.artifact.exists():
                    os.replace(self.artifact, self.staged_artifact)
                os.replace(backup, self.artifact)
                raise
