"""Operator settings only. Listing does not open a worktree or resolve a CLI."""

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .runner import RECIPES

_MISSING = object()


@dataclass(frozen=True)
class Project:
    name: str | None
    path: Path
    recipes: tuple[str, ...]


def local_path(value):
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("Configure an absolute local project path")
    path = Path(value)
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        raise ValueError("Configure an absolute local project path")
    return path


def load(settings):
    entries = settings.get("projects", _MISSING)
    if entries is _MISSING:
        path = settings.get("project", "")
        if not path:
            return "single", []
        recipe = settings.get("recipe", "unittest")
        if recipe not in RECIPES:
            raise ValueError("Unknown Switchyard recipe")
        return "single", [Project(None, local_path(path), (recipe,))]

    if not isinstance(entries, list):
        raise ValueError(
            "Configure projects as a list of name, path and recipes entries"
        )
    projects = []
    names, paths = set(), set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) != {"name", "path", "recipes"}:
            raise ValueError(f"projects[{index}] needs exactly name, path and recipes")
        name, recipes = entry["name"], entry["recipes"]
        if not isinstance(name, str) or not re.fullmatch(
            r"[a-z][a-z0-9_-]{0,47}", name
        ):
            raise ValueError(f"Invalid project name at projects[{index}]")
        path = local_path(entry["path"])
        if ".." in path.parts or path.parent == path or os.path.isreserved(path):
            raise ValueError(f"Use a direct project directory at projects[{index}]")
        if name in names or path in paths:
            raise ValueError(f"Duplicate project name or path at projects[{index}]")
        if (
            not isinstance(recipes, list)
            or not recipes
            or any(item not in RECIPES for item in recipes)
            or len(set(recipes)) != len(recipes)
        ):
            raise ValueError(f"Choose distinct built-in recipes at projects[{index}]")
        names.add(name)
        paths.add(path)
        projects.append(Project(name, path, tuple(recipes)))
    return "registry", projects


def select(settings, project, recipe):
    mode, projects = load(settings)
    if mode == "single":
        if project is not None or recipe is not None:
            raise ValueError(
                "Single-project mode: call switchyard_check or switchyard_run without arguments"
            )
        if not projects:
            raise ValueError("Configure a trusted project first")
        return projects[0].path, projects[0].recipes[0]
    if not projects:
        raise ValueError("No projects enabled in the registry")
    for entry in projects:
        if entry.name == project and recipe in entry.recipes:
            return entry.path, recipe
    raise ValueError(
        "Choose both a project name and one of its recipes from switchyard_projects"
    )
