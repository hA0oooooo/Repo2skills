import tempfile
import unittest
from pathlib import Path

from src.files import DEFAULT_REPO, save, write
from src.index import build_index


class IndexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.outputs = self.root / "outputs"
        pr = {
            "number": 5,
            "url": f"https://github.com/{DEFAULT_REPO}/pull/5",
            "merged_at": "2026-12-01T00:00:00Z",
        }
        save(
            self.root / "data/catalog.json",
            {"repository": DEFAULT_REPO, "merged_pull_requests": [pr], "tasks": []},
        )
        self.log = self.outputs / "log/general-hardening/pr-5/evidence.json"
        self.entry = {
            "repo": DEFAULT_REPO,
            "pr_number": 5,
            "mode": "general-hardening",
            "windows": [],
            "skills": [
                {
                    "title": "Example",
                    "kind": "summary",
                    "file": "example.md",
                    "sources": ["pr"],
                }
            ],
            "evidence": {"pr": [{"label": "PR"}]},
        }
        save(self.log, self.entry)
        write(
            self.outputs / "summaries/pr-5/example.md",
            "# Example\n\nUpdated documentation.\n",
        )

    def test_summary_and_unindexed_output(self):
        self.assertIn("1 个仅记录摘要", build_index(self.root))
        self.assertIn(
            "summaries/pr-5/example.md",
            (self.outputs / "README.md").read_text(),
        )
        write(self.outputs / "general-hardening/pr-5/old.md", "obsolete")
        with self.assertRaisesRegex(ValueError, "Unindexed"):
            build_index(self.root)

    def test_unresolved_citation_blocks_index(self):
        self.entry["evidence"] = {}
        save(self.log, self.entry)
        with self.assertRaisesRegex(ValueError, "citation"):
            build_index(self.root)
        self.assertFalse((self.outputs / "README.md").exists())
