#!/usr/bin/env python3
"""Compute unified diff between two directories.

Usage: python diff_dirs.py <old_dir> <new_dir> [--max-lines N]
"""

import argparse
import difflib
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from itertools import chain, islice

_DEFAULT_MAX_LINES = 1000


@dataclass
class DiffResult:
    """Result of comparing two directories."""

    diff_text: str
    files_modified: list[str] = field(default_factory=list)


def compare_dirs(old_dir: str, new_dir: str, max_lines: int = 0) -> DiffResult:
    """Compare two directories and return unified diff plus list of modified files.

    Args:
        old_dir: Original directory.
        new_dir: Modified directory.
        max_lines: Max diff output lines (0 = unlimited).

    Returns:
        DiffResult with diff_text and files_modified (relative paths).
    """
    return _render_diff(_file_diffs(old_dir, new_dir), max_lines)


def _file_diffs(old_dir: str, new_dir: str) -> Iterator[tuple[str, str]]:
    all_rel_paths: set[str] = set()
    for d in (old_dir, new_dir):
        for root, _, files in os.walk(d):
            for fname in files:
                all_rel_paths.add(os.path.relpath(os.path.join(root, fname), d))

    for rel_path in sorted(all_rel_paths):
        old_path = os.path.join(old_dir, rel_path)
        new_path = os.path.join(new_dir, rel_path)
        old_exists = os.path.exists(old_path)
        new_exists = os.path.exists(new_path)

        old_lines = []
        if old_exists:
            with open(old_path, encoding="utf-8", errors="replace") as f:
                old_lines = f.readlines()

        new_lines = []
        if new_exists:
            with open(new_path, encoding="utf-8", errors="replace") as f:
                new_lines = f.readlines()

        if old_exists == new_exists and old_lines == new_lines:
            continue

        diff = difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
        )
        diff_text = "".join(diff)
        if not diff_text:
            # Empty additions/deletions have no text hunks, but still change
            # artifacts (e.g. a Python package marker) and need attribution.
            old_label = f"a/{rel_path}" if old_exists else "/dev/null"
            new_label = f"b/{rel_path}" if new_exists else "/dev/null"
            diff_text = f"--- {old_label}\n+++ {new_label}\n"
        yield rel_path, diff_text


def _line_count(text: str) -> int:
    return text.count("\n") + int(not text.endswith("\n"))


def _render_diff(changes: Iterable[tuple[str, str]], max_lines: int) -> DiffResult:
    parts: list[str] = []
    total_lines = 0
    skipped_files: list[str] = []
    files_modified: list[str] = []

    for rel_path, diff_text in changes:
        files_modified.append(rel_path)
        diff_lines = _line_count(diff_text)
        if max_lines > 0 and total_lines + diff_lines > max_lines:
            remaining = max_lines - total_lines
            if remaining > 0:
                truncated = diff_text.split("\n")
                parts.append("\n".join(truncated[:remaining]))
                parts.append(f"... ({diff_lines - remaining} more lines truncated)")
            skipped_files.append(rel_path)
            total_lines = max_lines
            continue

        parts.append(diff_text)
        total_lines += diff_lines

    if skipped_files:
        parts.append(f"\n... {len(skipped_files)} file(s) truncated: {', '.join(skipped_files)}")

    return DiffResult(
        diff_text="\n".join(parts),
        files_modified=files_modified,
    )


def matches_changelog(old_dir: str, new_dir: str, files: list[str], diff: str) -> bool:
    """Verify the CLI rendering, including custom --max-diff-lines limits.

    File separators are not charged to the line budget. The footer identifies
    the first omitted or partial file, even at an exact file boundary.
    """
    changes = _file_diffs(old_dir, new_dir)
    # Even an allegedly complete diff need not retain more than its claimed length.
    limit = _line_count(diff) + 1
    footer = re.search(r"\n\n\.\.\. (\d+) file\(s\) truncated: [^\n]*\Z", diff)
    if footer:
        first = len(files) - int(footer.group(1))
        if not 0 <= first < len(files):
            return False
        prefix = list(islice(changes, first + 1))
        if len(prefix) != first + 1:
            return False
        limit = sum(_line_count(text) for _, text in prefix[:-1])
        partial = re.search(r"\n\.\.\. \((\d+) more lines truncated\)\Z", diff[:footer.start()])
        if partial:
            limit += _line_count(prefix[-1][1]) - int(partial.group(1))
        if limit <= 0 or limit > _line_count(diff):
            return False
        changes = chain(prefix, changes)
    return _render_diff(changes, limit) == DiffResult(diff, files)


def diff_dirs(old_dir: str, new_dir: str, max_lines: int = _DEFAULT_MAX_LINES) -> str:
    """Compare two directories and return unified diff as text (backward-compatible wrapper)."""
    return compare_dirs(old_dir, new_dir, max_lines=max_lines).diff_text


def main() -> None:
    parser = argparse.ArgumentParser(description="Compute unified diff between two directories")
    parser.add_argument("old_dir", help="Original directory")
    parser.add_argument("new_dir", help="Modified directory")
    parser.add_argument(
        "--max-lines",
        type=int,
        default=_DEFAULT_MAX_LINES,
        help=f"Max diff output lines (0=unlimited, default={_DEFAULT_MAX_LINES})",
    )
    args = parser.parse_args()
    result = diff_dirs(args.old_dir, args.new_dir, max_lines=args.max_lines)
    if result:
        print(result)
    else:
        print("No differences found.")


if __name__ == "__main__":
    main()
