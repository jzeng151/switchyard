"""Shared scoped source sample for launch, completion and approval hints."""

import hashlib
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass
class AdvisoryScan:
    """One policy-checked pass. A hardlink makes the entire sample private."""

    check_read: Callable
    allow_hardlinks: bool
    shareable: bool = True

    def check_source(self, info):
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or info.st_nlink < 1
        ):
            raise PermissionError
        if info.st_nlink > 1:
            if not self.allow_hardlinks:
                raise PermissionError
            self.shareable = False


def fingerprint(root, name, *, advisory=None):
    # Only the profile advisory has SDK policy. Keep the isolated supervisor
    # independent of both the SDK and the profile's Windows metadata reader.
    if advisory is not None:
        from . import queue_windows as windows

    digest = hashlib.sha256()

    def fail(exc):
        raise exc

    def check_directory(path):
        if advisory is not None:
            windows.directory(path)
            if advisory.check_read(path):
                raise PermissionError

    try:
        total = 0
        python = name == "unittest"
        limit = 32_000_000 if python else 256_000_000
        scope = root / "tests" if python else root
        check_directory(scope)
        for directory, dirs, files in os.walk(scope, onerror=fail):
            if not python:
                dirs[:] = [
                    d
                    for d in dirs
                    if d.lower()
                    not in {
                        ".git",
                        "node_modules",
                        "dist",
                        "build",
                        ".next",
                        "coverage",
                        "test-results",
                        "playwright-report",
                    }
                ]
            dirs.sort()
            if any(
                (Path(directory) / d).is_junction()
                or (Path(directory) / d).is_symlink()
                for d in dirs
            ):
                return None
            if advisory is not None:
                for child in dirs:
                    check_directory(Path(directory) / child)
            for filename in sorted(files):
                if not filename.lower().endswith(
                    ".py"
                    if python
                    else (
                        ".js",
                        ".jsx",
                        ".mjs",
                        ".cjs",
                        ".ts",
                        ".tsx",
                        ".mts",
                        ".cts",
                        ".html",
                        ".css",
                        ".json",
                        ".vue",
                        ".svelte",
                    )
                ):
                    continue
                p = Path(directory) / filename
                if p.is_symlink():
                    return None
                info = p.stat() if advisory is None else p.lstat()
                if advisory is not None:
                    advisory.check_source(info)
                    if advisory.check_read(p):
                        return None
                size = info.st_size
                if total + size > limit:
                    return None
                # Stream the full content, not just a prefix. Don't let a
                # growing file bypass the byte budget or silently shrink.
                content = hashlib.sha256()
                remaining = size
                with p.open("rb") as source:
                    if advisory is not None:
                        opened = os.fstat(source.fileno())
                        advisory.check_source(opened)
                        if not os.path.samestat(info, opened):
                            return None
                    while remaining:
                        chunk = source.read(min(remaining, 256 * 1024))
                        if not chunk:
                            return None
                        content.update(chunk)
                        remaining -= len(chunk)
                    if source.read(1):
                        return None
                    if advisory is not None:
                        advisory.check_source(os.fstat(source.fileno()))
                total += size
                digest.update(p.relative_to(root).as_posix().encode() + b"\0")
                digest.update(content.digest())
        return digest.hexdigest()
    except (OSError, ValueError):
        return None


def compare(earlier, later):
    if not earlier or not later:
        return "unknown"
    return "unchanged" if earlier == later else "changed"
