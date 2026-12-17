import unittest

from src.extract import validate_cards
from src.supplement import material


class SupplementTests(unittest.TestCase):
    def inventory(self, body="", files=()):
        return {
            "pr": {
                "user": {"login": "author"},
                "title": "Survey",
                "number": 1,
                "head": {"sha": "abc"},
                "body": body,
            },
            "pages": {
                "comments": [],
                "reviews": [],
                "inline": [],
                "files": [list(files)],
            },
        }

    def test_single_version_without_rollouts_or_diffs(self):
        inv = self.inventory(body="Only half of the sites are observed.")
        refs, primary = material(inv, "tasks/a/b/survey", {})
        card = {
            "title": "Estimate missing sites",
            "markdown": "Compare site groups.",
            "topic": "Sampling",
            "sources": ["pr:body"],
        }
        validate_cards([card], refs.keys(), primary)
        with self.assertRaises(ValueError):
            validate_cards([card], refs.keys())

    def test_added_design_is_scoped_to_one_task(self):
        inv = self.inventory(
            files=[
                {
                    "filename": f"tasks/a/b/{task}/instruction.md",
                    "status": "added",
                    "patch": "@@ -0 +1 @@\n+Estimate missing sites",
                }
                for task in ["survey", "other"]
            ]
        )
        refs, primary = material(inv, "tasks/a/b/survey", {})
        self.assertEqual(primary, {"file:1"})
        self.assertEqual(refs["file:1"][0]["text"], "Estimate missing sites")
        self.assertNotIn("file:2", refs)
