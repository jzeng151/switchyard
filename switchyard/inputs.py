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
        limit = 32_000_000 if python else 256_000_000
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
                if p.is_symlink():
                    return None
                size = p.stat().st_size
                if total + size > limit:
                    return None
                # Stream the full content, not just a prefix. Don't let a
                # growing file bypass the byte budget or silently shrink.
                content = hashlib.sha256()
                remaining = size
                with p.open("rb") as source:
                    while remaining:
                        chunk = source.read(min(remaining, 256 * 1024))
                        if not chunk:
                            return None
                        content.update(chunk)
                        remaining -= len(chunk)
                    if source.read(1):
                        return None
                total += size
                digest.update(p.relative_to(root).as_posix().encode() + b"\0")
                digest.update(content.digest())
        return digest.hexdigest()
    except OSError:
        return None


def compare(earlier, later):
    if not earlier or not later:
        return "unknown"
    return "unchanged" if earlier == later else "changed"
