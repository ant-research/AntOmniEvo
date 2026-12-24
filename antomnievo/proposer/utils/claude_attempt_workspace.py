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
from pathlib import Path

from antomnievo.common.utils.fs_utils import snapshot_files


def _plain_tree(root: Path, *, skip_validation: bool = False) -> None:
    """Do not follow links to the live candidate or publish special files."""
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Expected a regular attempt directory")
    for directory, dirs, files in os.walk(root):
        if skip_validation and Path(directory) == root and "val_system_run" in dirs:
            dirs.remove("val_system_run")
        for name in dirs + files:
            path = Path(directory, name)
            if not (stat.S_ISDIR(path.lstat().st_mode) or stat.S_ISREG(path.lstat().st_mode)):
                raise ValueError("Attempt workspace contains a symlink or special file")


def _copy_tree(source: Path, target: Path, *, skip_validation: bool = False) -> None:
    _plain_tree(source, skip_validation=skip_validation)

    def ignore(directory, names):
        if skip_validation and Path(directory) == source:
            return {"val_system_run"} & set(names)
        return set()

    shutil.copytree(source, target, symlinks=True, ignore=ignore)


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


class ClaudeAttemptWorkspace:
    """One attempt's copied artifact/data trees and explicitly allowed outputs."""

    def __init__(self, artifact_dir: str, data_dir: str, temp_dir: str):
        self.artifact = Path(artifact_dir).absolute()
        self.data = Path(data_dir).absolute()
        self.temp = Path(temp_dir)
        self.staged_artifact = self.temp / "artifact"
        self.staged_data = self.temp / "data"
        _copy_tree(self.artifact, self.staged_artifact)
        # Validation records are neither a legitimate analysis input nor an
        # output. Don't materialize them in the staged workspace.
        _copy_tree(self.data, self.staged_data, skip_validation=True)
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

    def publish_analysis(self, result_path: str, before: tuple[int, int, int, int] | None) -> None:
        _plain_tree(self.staged_data)
        staged = self.analysis_output(result_path)
        after = file_state(staged)
        if after is None or after == before:
            raise ValueError("Analysis result file was not written by the successful attempt")
        dest = Path(result_path).absolute()
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged, dest)

    def publish_mutation(self, changelog_path: str) -> None:
        _plain_tree(self.staged_artifact)
        _plain_tree(self.staged_data)
        # A healthy response with no artifact modification is still a failed
        # mutation. In particular it must not publish a changelog-only edit.
        if snapshot_files(str(self.staged_artifact)) == self._artifact_before:
            return
        changelog = Path(changelog_path).absolute()
        staged_changelog = self.staged_data / changelog.relative_to(self.data)
        prior = changelog.read_bytes() if file_state(changelog) is not None else b""
        proposed = staged_changelog.read_bytes() if file_state(staged_changelog) is not None else b""
        if not proposed.startswith(prior):
            raise ValueError("The successful attempt did not preserve the existing changelog")
        # Keep the original until both publications have succeeded. A
        # cancelled/failed invocation never reaches here.
        backup = self.temp / "previous-artifact"
        os.replace(self.artifact, backup)
        try:
            os.replace(self.staged_artifact, self.artifact)
            if proposed != prior:
                os.replace(staged_changelog, changelog)
        except BaseException:
            if self.artifact.exists():
                os.replace(self.artifact, self.staged_artifact)
            os.replace(backup, self.artifact)
            raise
