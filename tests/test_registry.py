"""Registry selection must fail closed before a check or approval exists."""

import unittest
from pathlib import Path

from switchyard import registry


class Registry(unittest.TestCase):
    def setUp(self):
        self.api = {"name": "api-1", "path": "C:/work/API", "recipes": ["unittest"]}
        self.legacy = {"project": "C:/work/legacy", "recipe": "vitest"}

    def test_only_absence_allows_single_project(self):
        self.assertEqual(
            registry.select(self.legacy, None, None), (Path("C:/work/legacy"), "vitest")
        )
        for entries in (None, [], {}, "", False, [self.api]):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                registry.select(dict(self.legacy, projects=entries), None, None)

    def test_bad_entry_disables_the_whole_registry(self):
        valid = {
            "name": "worker_2",
            "path": "D:/日本語/test work",
            "recipes": ["npm-test", "npm-build", "playwright", "vitest"],
        }
        bad = [
            None,
            "x",
            {},
            {"name": "worker"},
            dict(valid, command="node"),
            dict(valid, name="api-1"),
            dict(valid, path=r"c:\work\api\."),
        ]
        bad.extend(
            dict(valid, name=name)
            for name in (None, "", "A", "0", "a/b", "a\n", "x" * 49)
        )
        bad.extend(
            dict(valid, path=path)
            for path in (
                None,
                "",
                "../test",
                "C:rel",
                "C:/",
                "C:/work/../api",
                r"\\host\share\app",
                r"\\?\C:\work",
            )
        )
        bad.extend(
            dict(valid, recipes=items)
            for items in ([], "vitest", None, [{}], ["vitest", "vitest"], ["npm-run"])
        )
        for entry in bad:
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                registry.select({"projects": [self.api, entry]}, "api-1", "unittest")
        settings = {"projects": [self.api, valid]}
        for recipe in valid["recipes"]:
            self.assertEqual(
                registry.select(settings, "worker_2", recipe),
                (Path(valid["path"]), recipe),
            )

    def test_windows_path_aliases_are_not_independent_projects(self):
        for path in (
            "C:/work/API.",
            "C:/work/API ",
            "C:/work/API:stream",
            "C:/work/NUL",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                registry.load(
                    {"projects": [self.api, dict(self.api, name="copy", path=path)]}
                )
