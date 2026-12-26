"""Shared scoped source sample for launch, completion and approval hints."""

import hashlib
import os
from pathlib import Path


def fingerprint(root, name):
    digest = hashlib.sha256()

    def fail(exc):
        raise exc

    try:
        total = 0
        python = name == "unittest"
        for directory, dirs, files in os.walk(
            root / "tests" if python else root, onerror=fail
        ):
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
                total += p.stat().st_size
                if total > 32000000 or p.is_symlink():
                    return None
                digest.update(p.relative_to(root).as_posix().encode() + b"\0")
                digest.update(hashlib.sha256(p.read_bytes()).digest())
        return digest.hexdigest()
    except OSError:
        return None


def compare(earlier, later):
    if not earlier or not later:
        return "unknown"
    return "unchanged" if earlier == later else "changed"
