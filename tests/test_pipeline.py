import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.archive import capture, net_diff, scope_events
from src.batch import batch, reusable
from src.endpoint import endpoint_parts, hunks
from src.extract import extract, extraction_key, validate_cards
from src.files import evidence_path, lines, read, save, window_id
from src.github import catalog, collect, scrub_json, timeline_order
from src.llm import GatewayError, active_key, read_response, usage_summary
from src.pr_summary import summarize
from src.publish import publish, window_record
from src.skill_evidence import (
    SOURCE_CHARS,
    read_evidence,
    select_evidence,
    skill_prompts,
)
from src.tasks import build_catalog
from src.windows import (
    TIMELINE_FORMAT,
    selected_windows,
    selection_batches,
    selection_context,
    summaries,
    trials,
)


class PipelineTests(unittest.TestCase):
    def write_reader_prompt(self, root):
        reader = root / "prompts/shared/read-skill-evidence.md"
        reader.parent.mkdir(parents=True)
        reader.write_text("Select source IDs")
        prioritizer = root / "prompts/shared/prioritize-evidence.md"
        prioritizer.parent.mkdir(parents=True, exist_ok=True)
        prioritizer.write_text("Prioritize complete actions")

    def test_gateway_preserves_retryable_stream_failure_code(self):
        response = io.BytesIO(
            b'data: {"type":"response.failed","response":{"error":{"code":"server_error"}}}\n'
        )
        response.headers = {"Content-Type": "text/event-stream"}
        from time import monotonic

        with self.assertRaises(GatewayError) as failure:
            read_response(response, monotonic() + 20)
        self.assertTrue(failure.exception.retryable)
        self.assertEqual(failure.exception.detail["code"], "server_error")

    def test_merged_pr_without_windows_writes_one_reusable_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prompt = root / "prompts/general-hardening/extract.md"
            prompt.parent.mkdir(parents=True)
            prompt.write_text("Summarize one PR")
            self.write_reader_prompt(root)
            inventory = {
                "repo": "acme/bench",
                "pr": {
                    "number": 3,
                    "state": "closed",
                    "merged": True,
                    "title": "Repair docs",
                    "head": {"sha": "commit"},
                    "body": "Clarify initial input",
                },
                "pages": {"comments": [], "reviews": [], "inline": [], "files": []},
            }
            model = Mock(model="profile", effort="high", calls=[])
            model.structured.return_value = {
                "kind": "summary",
                "title": "输入说明",
                "markdown": "明确输入边界",
                "sources": ["pr:body"],
            }
            first = summarize(root, inventory, [], model)
            self.assertEqual(summarize(root, inventory, [], model), first)
            model.structured.assert_called_once()
            evidence = read(
                root
                / "outputs/log/general-hardening/repos/acme/bench/pr-3/evidence.json"
            )
            self.assertEqual(evidence["scope"], "pr")
            self.assertEqual(len(evidence["skills"]), 1)
            self.assertFalse(evidence["windows"])
            self.assertEqual([path.name for path in first.iterdir()], ["run.json"])

    def test_general_summary_combines_parts_and_stores_only_final_skill(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot = root / "snapshot"
            window = {
                "repo": "acme/bench",
                "pr_number": 3,
                "first_event_id": "comments:1",
            }
            manifest = {"window": window, "window_id": "w", "endpoint_results": {}}
            save(snapshot / "manifest.json", manifest)
            lines(snapshot / "events.jsonl", [])
            prompt = root / "prompts/general-hardening/extract.md"
            prompt.parent.mkdir(parents=True)
            prompt.write_text("Summarize one PR")
            self.write_reader_prompt(root)
            inventory = {
                "repo": "acme/bench",
                "pr": {
                    "number": 3,
                    "state": "closed",
                    "merged": True,
                    "title": "Test design",
                    "head": {"sha": "c"},
                },
                "pages": {"files": []},
            }
            parts = [
                (
                    "x" * 1300,
                    {
                        "diff:net:1": [
                            {
                                "label": "generator",
                                "text": "+condition",
                                "start": 1,
                                "end": 1,
                            }
                        ]
                    },
                ),
                (
                    "y" * 1300,
                    {
                        "diff:net:2": [
                            {
                                "label": "verifier",
                                "text": "+check",
                                "start": 1,
                                "end": 1,
                            }
                        ]
                    },
                ),
            ]
            model = Mock(model="profile", effort="high", calls=[])
            model.structured.side_effect = [
                {"evidence": [{"id": "diff:net:1", "detail": "First"}]},
                {"evidence": [{"id": "diff:net:2", "detail": "Second"}]},
                {
                    "kind": "skill",
                    "title": "Final",
                    "markdown": "Combined evidence",
                    "sources": ["w1/diff:net:1", "w1/diff:net:2"],
                },
            ]
            with (
                patch("src.pr_summary.verify", return_value=manifest),
                patch("src.pr_summary.endpoint_parts", return_value=parts),
            ):
                receipt = summarize(root, inventory, [snapshot], model, 2500)
                self.assertEqual(
                    summarize(root, inventory, [snapshot], model, 2500), receipt
                )
            self.assertEqual(model.structured.call_count, 3)
            self.assertEqual(len(read(receipt / "run.json")["cards"]), 1)
            self.assertEqual([path.name for path in receipt.iterdir()], ["run.json"])
            final = model.structured.call_args.args[1]["context"]
            self.assertIn("+condition", final)
            self.assertIn("+check", final)
            log = read(
                root
                / "outputs/log/general-hardening/repos/acme/bench/pr-3/evidence.json"
            )
            self.assertEqual(
                log["skills"][0]["sources"], ["w/diff:net:1", "w/diff:net:2"]
            )

    def test_reader_reuses_original_blocks_and_namespaces_per_window(self):
        model = Mock()
        model.structured.return_value = {
            "evidence": [{"id": "diff:net:1", "detail": "change"}]
        }
        cache = {}
        for prefix in ("", "window1/"):
            key = prefix + "diff:net:1"
            _, picked = read_evidence([("same block", {key: []})], model, "read", cache)
            self.assertEqual(picked, {key: "change"})
        model.structured.assert_called_once()

    def test_core_actions_precede_optional_examples(self):
        model = Mock()
        refs = {k: [{"label": "code", "text": k * 500}] for k in "abc"}
        model.structured.side_effect = [
            {"evidence": [{"id": k, "detail": "change"} for k in refs]},
            {"groups": [{"ids": ["a"], "extra": ["b"]}, {"ids": ["c"]}]},
        ]
        stats = {}
        _, selected = select_evidence(
            [("context", refs)],
            model,
            "read",
            "prioritize",
            1150,
            "statistical-inference",
            stats,
        )
        self.assertEqual(set(selected), {"a", "c"})
        self.assertEqual(stats["omitted_groups"], 0)

    def test_window_prioritization_keeps_complementary_sources_together(self):
        parts = [
            ("first", {"diff:net:1": [{"label": "generator", "text": "x" * 600}]}),
            (
                "second",
                {
                    "diff:net:2": [{"label": "verifier", "text": "y" * 600}],
                    "diff:net:3": [{"label": "supporting", "text": "z" * 900}],
                },
            ),
        ]
        model = Mock()
        model.structured.side_effect = [
            {"evidence": [{"id": "diff:net:1", "detail": "generation rule"}]},
            {
                "evidence": [
                    {"id": "diff:net:2", "detail": "matching verifier rule"},
                    {"id": "diff:net:3", "detail": "supporting detail"},
                ]
            },
            {
                "groups": [
                    {"ids": ["diff:net:1", "diff:net:2"]},
                    {"ids": ["diff:net:3"]},
                ]
            },
        ]
        stats = {}
        context, refs = select_evidence(
            parts, model, "Read", "Prioritize", 1500, "statistical-inference", stats
        )
        self.assertEqual(stats["evidence_sources"], 3)
        self.assertEqual(stats["omitted_groups"], 1)
        self.assertLessEqual(len(context), 1500)
        self.assertEqual(set(refs), {"diff:net:1", "diff:net:2"})
        self.assertIn("x" * 600, context)
        self.assertIn("y" * 600, context)

    def test_key_file_selects_only_active_entry(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "key"
            p.write_text("# option: inactive-example\n\nactive-example\n")
            self.assertEqual(active_key(p), "active-example")
            p.write_text("active-example\nsecond-example\n")
            with self.assertRaisesRegex(
                ValueError, "^Expected exactly one uncommented API key$"
            ):
                active_key(p)

    def test_publication_groups_windows_by_topic_and_isolates_prs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = "harbor-framework/terminal-bench-science"

            def generate(
                number,
                wid,
                topic,
                body,
                *,
                owner=repo,
                mode="statistical-inference",
                status="cards",
                schema_version=1,
            ):
                m = {
                    "schema_version": schema_version,
                    "window": {
                        "pr_number": number,
                        "repo": owner,
                        "task_id": "ambient-rna",
                        "before_version": "old",
                        "after_version": "new",
                        "before_comment_ids": ["comments:1"],
                    },
                    "window_id": wid,
                    "snapshot_id": "s1",
                    "endpoint_results": {
                        "before": [{"passed": 2, "valid": 3}],
                        "after": [{"passed": 1, "valid": 3}],
                    },
                    "gaps": [],
                    "url": f"https://github.com/{owner}/pull/{number}",
                }
                dest = evidence_path(root, owner, number) / "extractions" / wid / body
                card = {
                    "title": "Action " + body,
                    "topic": topic,
                    "markdown": body,
                    "sources": ["comments:1", "diff:net:1"],
                }
                response = (
                    {"status": status, "cards": [card]}
                    if status == "cards"
                    else {"status": status, "reason": "No statistical mapping"}
                )
                snapshot = evidence_path(root, owner, number) / "windows" / wid / "s1"
                lines(
                    snapshot / "events.jsonl",
                    [
                        {
                            "id": "comments:1",
                            "actor": "reviewer",
                            "time": "date",
                            "url": "url",
                            "body": "source comment outside the selected context",
                        }
                    ],
                )
                excerpt = {
                    "label": "a/task.py b/task.py",
                    "start": 2,
                    "end": 2,
                    "text": "+change",
                }
                record = window_record(
                    root, snapshot, m, dest, response, {"diff:net:1": [excerpt]}
                )
                return [
                    root / name
                    for name in publish(
                        root, m, mode, record, response.get("cards", [])
                    )
                ]

            (initial,) = generate(764, "w1", "混合模型", "first experiment")
            generate(764, "w2", "混合模型", "second experiment")
            (other,) = generate(765, "w1", "混合模型", "another PR")
            (foreign,) = generate(
                764, "w1", "混合模型", "another repository", owner="acme/bench"
            )
            self.assertIn("first experiment", initial.read_text())
            self.assertIn("second experiment", initial.read_text())
            (updated,) = generate(764, "w1", "测量校准", "changed experiment")
            self.assertNotIn("first experiment", initial.read_text())
            self.assertIn("changed experiment", updated.read_text())
            self.assertIn("another PR", other.read_text())
            self.assertIn("another repository", foreign.read_text())
            generate(764, "w1", "", "skip", status="skip")
            self.assertFalse(updated.exists())
            self.assertTrue(initial.exists())
            self.assertNotIn("comments:1", initial.read_text())
            self.assertNotIn("http", initial.read_text())
            logs = root / "outputs/log"
            stat = read(logs / "statistical-inference/pr-764/evidence.json")
            self.assertEqual(
                [(w["window_id"], w["status"]) for w in stat["windows"]],
                [("w1", "skip"), ("w2", "cards")],
            )
            self.assertEqual(stat["skills"][0]["sources"], ["comments:1", "diff:net:1"])
            self.assertEqual(stat["windows"][0]["events"][0]["roles"], ["diagnosis"])
            self.assertEqual(
                stat["windows"][1]["sources"]["diff:net:1"],
                [{"label": "a/task.py b/task.py", "start": 2, "end": 2}],
            )
            self.assertEqual(stat["windows"][0]["rollout"]["before"][0]["passed"], 2)
            (upgraded,) = generate(
                765, "w-new", "混合模型", "new capture", schema_version=2
            )
            self.assertIn("new capture", upgraded.read_text())
            self.assertNotIn("another PR", upgraded.read_text())

    def test_usage_keeps_missing_receipts_and_does_not_double_count_reasoning(self):
        receipt = {
            "input_tokens": 31,
            "output_tokens": 19,
            "total_tokens": 50,
            "output_tokens_details": {"reasoning_tokens": 11},
        }
        counted = usage_summary([{"usage": receipt}, {"usage": receipt}])
        self.assertEqual(counted["totals"]["total_tokens"], 100)
        self.assertIsNone(usage_summary([{"usage": None}])["totals"])
        self.assertEqual(usage_summary([])["totals"]["total_tokens"], 0)

    def test_timeline_uses_github_order_and_includes_inline_notes(self):
        discussion = [
            {"id": "comments:1", "kind": "comments", "time": "02"},
            {"id": "reviews:2", "kind": "reviews", "time": "04"},
            {"id": "inline:3", "kind": "inline", "time": "03", "review_id": 2},
        ]
        commits = [{"sha": "a", "commit": {"committer": {"date": "01"}}}]
        activity = [
            {"event": "commented", "id": 1},
            {"event": "committed", "sha": "a"},
            {"event": "reviewed", "id": 2},
        ]
        ordered = ["comments:1", "commit:a", "reviews:2", "inline:3"]
        self.assertEqual(timeline_order(discussion, commits, activity), ordered)
        self.assertEqual(
            timeline_order(discussion, commits),
            ["commit:a", "comments:1", "inline:3", "reviews:2"],
        )

    def test_reported_sha_must_match_requested_endpoint(self):
        before, after = "a" * 40, "b" * 40
        inv = {
            "repo": "test/bench",
            "pr": {"number": 1, "state": "closed", "merged": True},
            "pages": {"commits": [[{"sha": before}, {"sha": after}]]},
        }
        spec = {
            "before_version": before,
            "after_version": after,
            "before_run_ids": ["b"],
            "after_run_ids": ["a"],
            "first_event_id": "b",
            "last_event_id": "a",
        }
        report = {
            "id": "b",
            "body": "Ran against PR head <code>ccccccc</code>",
            "parent": None,
            "review_id": None,
        }
        compare = [
            {
                "status": "ahead",
                "merge_base_commit": {"sha": before},
                "commits": [],
                "total_commits": 0,
            }
        ]
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("src.archive.pages", return_value=compare),
            patch("src.archive.events", return_value=[report, {**report, "id": "a"}]),
            patch("src.archive.timeline_order", return_value=["b", "a"]),
            self.assertRaisesRegex(ValueError, "another revision"),
        ):
            capture(Path(folder), inv, spec)

    def test_failed_task_does_not_send_partial_summary(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = "owner/repo"
            pr = {
                "number": 4,
                "merged_at": "date",
                "task_path": "tasks/test",
                "url": "https://github.com/owner/repo/pull/4",
            }
            save(
                root / "catalog.json",
                {
                    "repository": repo,
                    "tasks": [
                        {
                            "task_id": "example",
                            "directory": "example",
                            "pull_requests": [pr],
                        }
                    ],
                },
            )
            save(
                evidence_path(root, repo, 4) / "inventory.json",
                {"pr": {"state": "closed", "merged": True}},
            )
            with (
                patch(
                    "src.batch.process_task", side_effect=RuntimeError("failed read")
                ),
                patch("src.batch.summarize") as summarize,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaisesRegex(RuntimeError, "Check records"):
                    batch(
                        root,
                        root / "catalog.json",
                        repo,
                        ["general-hardening", "statistical-inference"],
                        Mock(),
                        0,
                    )
                summarize.assert_not_called()

    def test_net_diff_skips_binary_material_before_fetch(self):
        with (
            patch("src.archive.repo_objects", return_value="db") as db,
            patch(
                "src.archive.git",
                side_effect=[b"generate.py\0counts.gz\0IM1\0", b"patch"],
            ) as git,
        ):
            patch_text, files = net_diff(Path("."), "owner/repo", "old", "new", "task")
        db.assert_called_once_with(Path("."), "owner/repo", {"old", "new"})
        self.assertEqual(files, ["IM1", "counts.gz"])
        self.assertEqual(patch_text, b"patch")
        self.assertEqual(git.call_args.args[-1], "generate.py")
        self.assertNotIn("counts.gz", git.call_args.args)

    def test_window_reads_all_human_text_and_only_net_diff(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "diffs").mkdir()
            (root / "diffs/net.patch").write_text(
                "diff --git a/task.py b/task.py\n@@ -1 +1 @@\n-old\n+final\n"
            )
            (root / "diffs/other.patch").write_text("trial code")
            lines(
                root / "events.jsonl",
                [
                    {
                        "id": "comments:1",
                        "body": "initial diagnosis",
                        "actor": "reviewer",
                    },
                    {
                        "id": "comments:2",
                        "body": "/run\n" + "x" * 4200 + " crucial rationale",
                        "actor": "author",
                    },
                    {"id": "comments:3", "body": "API error", "actor": "ci[bot]"},
                    {"id": "comments:4", "body": "final decision", "actor": "author"},
                    {
                        "id": "comments:5",
                        "body": "independent regrade",
                        "actor": "reviewer",
                        "time": "date",
                        "sha": "abc",
                    },
                    {
                        "id": "comments:6",
                        "body": "outside",
                        "actor": "author",
                        "scope": "linked",
                    },
                    {
                        "id": "comments:7",
                        "body": "other task",
                        "actor": "author",
                        "path": "tasks/other/file",
                    },
                ],
            )
            manifest = {
                "author": "author",
                "window": {
                    "before_comment_ids": ["comments:1"],
                    "decision_comment_ids": ["comments:4"],
                    "audit_ids": ["comments:5"],
                },
                "endpoint_results": {},
            }
            parts = endpoint_parts(root, manifest, 2300, item_budget=900)
            text = "".join(t for t, _ in parts)
            for required in (
                "initial diagnosis",
                "crucial rationale",
                "final decision",
                "independent regrade",
                "audit · participant reviewer · date · review SHA abc",
                "+final",
            ):
                self.assertIn(required, text)
            self.assertEqual(text.count("independent regrade"), 1)
            for excluded in ("/run", "API error", "outside", "trial code"):
                self.assertNotIn(excluded, text)
            self.assertTrue(all(len(t) <= 2300 for t, _ in parts))

    def test_selection_keeps_non_adjacent_compatible_revisions(self):
        task = "tasks/life-sciences/biology/example"

        def commit(sha):
            return {
                "kind": "commit",
                "id": "commit:" + sha,
                "sha": sha,
                "message": "revise",
            }

        def report(ident, heading, prefix, status, path=task):
            body = (
                f"## {heading} Agent Trial Results\n"
                f"#### `example`\n<sub><code>{path}</code></sub>\n"
                f"| `model` (`agent`) | {status} | Average |\n"
            )
            rows = trials({"id": ident, "body": body, "url": "x"})
            return {
                "kind": "comments",
                "id": ident,
                "actor": "actions[bot]",
                "excerpt": body,
                "reported_sha": prefix,
                "runs": summaries(rows),
            }

        timeline = [
            commit("a" * 40),
            report("before", "", "a" * 7, "✅"),
            {
                "kind": "comments",
                "id": "review",
                "actor": "maintainer",
                "excerpt": "Add a second validation condition",
                "runs": [],
            },
            commit("b" * 40),
            report("hinted", "Hinted", "b" * 7, "✅"),
            report(
                "different-task", "", "b" * 7, "❌", "tasks/life-sciences/biology/other"
            ),
            commit("c" * 40),
            report("after", "", "c" * 7, "❌"),
        ]
        timeline += [
            {
                "kind": "comments",
                "id": str(i),
                "actor": "actions[bot]",
                "excerpt": "x" * 2200,
                "runs": [],
            }
            for i in range(20)
        ]
        context = selection_context(
            {"title": "Example", "timeline": timeline}, task, allow_unlabeled=False
        )
        self.assertLess(len(json.dumps(context, ensure_ascii=False)), 24000)
        self.assertEqual(
            [row["id"] for row in context["timeline"]], ["before", "review", "after"]
        )
        response = {
            "windows": [
                {
                    "before_event_id": "before",
                    "after_event_id": "after",
                    "before_comment_ids": ["review"],
                    "summary": "Retained revision",
                }
            ]
        }
        window = next(selected_windows(context, response))
        self.assertEqual(window["after_version"], "c" * 40)
        self.assertEqual(window["first_event_id"], "before")
        self.assertEqual(window["version_basis"]["after"], "reported PR head")
        response["windows"][0]["after_event_id"] = "hinted"
        with self.assertRaisesRegex(ValueError, "not comparable"):
            list(selected_windows(context, response))

        long_note = {
            "kind": "comments",
            "id": "author",
            "actor": "creator",
            "excerpt": "research evidence\n\n" * 4000 + "retained change at the end",
            "runs": [],
        }
        timeline.insert(3, long_note)
        context = selection_context(
            {"title": "Example", "author": "creator", "timeline": timeline},
            task,
            allow_unlabeled=False,
        )
        parts = list(selection_batches(context, 5000))
        self.assertGreater(len(parts), 1)
        self.assertTrue(
            all(len(json.dumps(p, ensure_ascii=False)) <= 5000 for p in parts)
        )
        self.assertTrue(
            any(
                "retained change at the end" in r.get("excerpt", "")
                for part in parts
                for r in part["timeline"]
            )
        )
        self.assertTrue(
            all(
                {"before", "after"} <= part["comparable_rollouts"][0]["batches"].keys()
                for part in parts
            )
        )

    def test_one_model_can_drop_without_pooling_its_trials_with_another(self):
        data = {
            "timeline": [
                {
                    "kind": "rollout",
                    "id": "b",
                    "sha": "1",
                    "version_basis": "reported PR head",
                    "revision_index": 1,
                },
                {"kind": "reviews", "id": "r"},
                {
                    "kind": "rollout",
                    "id": "a",
                    "sha": "2",
                    "version_basis": "reported PR head",
                    "revision_index": 2,
                },
            ],
            "comparable_rollouts": [{"batches": {"b": [1, 3, 0], "a": [2, 4, 2]}}],
        }
        window = {
            "before_event_id": "b",
            "after_event_id": "a",
            "decision_comment_ids": ["r"],
            "summary": "change",
            "change_kind": "added_inference",
        }
        self.assertFalse(list(selected_windows(data, {"windows": [window]})))
        data["comparable_rollouts"].append(
            {"batches": {"b": [1, 1, 0], "a": [0, 3, 0]}}
        )
        self.assertEqual(len(list(selected_windows(data, {"windows": [window]}))), 1)
        window["change_kind"] = "calibration"
        self.assertFalse(list(selected_windows(data, {"windows": [window]})))

    def test_selection_previews_preserve_every_discussion_id_and_tail(self):
        rows = [
            {"kind": "comments", "id": str(i), "excerpt": "start" + "x" * 2600 + "tail"}
            for i in range(15)
        ]
        context = {"timeline": rows, "comparable_rollouts": []}
        batches = list(selection_batches(context, 6000))
        self.assertTrue(
            all(len(json.dumps(b, ensure_ascii=False)) <= 6000 for b in batches)
        )
        self.assertEqual(
            {
                row["id"]
                for batch in batches
                for row in batch["timeline"]
                if row["excerpt"].endswith("tail")
            },
            set(map(str, range(15))),
        )
        self.assertTrue(all(len(row["excerpt"]) > 2600 for row in rows))

    def test_dropped_code_is_signaled_as_missing_evidence(self):
        parts = [("block", {"diff:net:1": [{"text": "x" * 900, "label": "generator"}]})]
        m = Mock()
        m.structured.side_effect = [
            {"evidence": [{"id": "diff:net:1", "detail": "rule"}]},
            {"groups": [{"ids": ["diff:net:1"]}]},
        ]
        stats = {}
        select_evidence(
            parts, m, "read", "prioritize", 600, "statistical-inference", stats
        )
        self.assertTrue(stats["lost_diff"])
        self.assertEqual(stats["omitted_groups"], 1)

    def test_skill_splits_large_diff_without_saving_model_io(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot = root / "snapshot"
            lines(snapshot / "events.jsonl", [])
            patchfile = snapshot / "diffs/net.patch"
            patchfile.parent.mkdir()
            patchfile.write_text(
                "diff --git a/generate.py b/generate.py\n@@ -1 +1 @@\n-previous\n+"
                + "+definition\n" * 240
                + " retained condition\n"
                + "diff --git a/solution.py b/solution.py\n@@ -1 +1 @@\n+second implemented change\n"
                + "diff --git a/data.tsv b/data.tsv\n@@ -1 +1 @@\n+RAW TABULAR FIXTURE\n"
            )
            mode = "statistical-inference"
            prompt = root / "prompts" / mode / "extract.md"
            prompt.parent.mkdir(parents=True)
            prompt.write_text("Extract evidenced changes")
            self.write_reader_prompt(root)
            manifest = {
                "window": {
                    "repo": "acme/bench",
                    "pr_number": 1,
                    "task_id": "example",
                    "first_event_id": "before",
                    "last_event_id": "after",
                },
                "window_id": "window",
                "snapshot_id": "snapshot",
                "endpoint_results": {},
                "gaps": [],
            }
            model = Mock(model="profile", effort="high", calls=[])
            expected = endpoint_parts(
                snapshot, manifest, 2600, item_budget=SOURCE_CHARS
            )
            evidence_text = ("retained condition", "second implemented change")
            cards = [
                {
                    "title": item,
                    "topic": item,
                    "markdown": "Describe the independent action.",
                    "sources": [
                        key
                        for _, refs in expected
                        for key, spans in refs.items()
                        if any(item in span["text"] for span in spans)
                    ],
                }
                for item in evidence_text
            ]
            model.structured.side_effect = [
                *(
                    {
                        "evidence": [
                            {"id": key, "detail": card["title"]}
                            for card in cards
                            for key in card["sources"]
                            if key in refs
                        ]
                    }
                    for _, refs in expected
                ),
                {"status": "cards", "cards": cards},
            ]
            with patch("src.extract.verify", return_value=manifest):
                run = extract(root, snapshot, mode, model, 2600)
            self.assertGreater(len(expected), 1)
            contexts = [
                call.args[1]["context"] for call in model.structured.call_args_list
            ]
            self.assertEqual(contexts[:-1], [text for text, _ in expected])
            self.assertTrue(all(len(text) <= 2600 for text in contexts))
            self.assertIn("retained condition", contexts[-1])
            self.assertIn("second implemented change", contexts[-1])
            self.assertNotIn("RAW TABULAR FIXTURE", "\n".join(contexts))
            self.assertEqual([p.name for p in run.iterdir()], ["run.json"])
            self.assertEqual(read(run / "run.json")["method_count"], 2)

    def test_old_and_new_result_tables(self):
        body = (
            "## 🧪 Agent Trial Results\n"
            "| `model` (`agent`)<sub>`effort=high`</sub> | ✅ | ⚠️ | ❌ | **1/3** |\n"
        )
        for raw in (body, body.replace(" **1/3** |", "")):
            rr = trials({"id": "comments:1", "url": "x", "body": raw})
            g = summaries(rr + rr)[0]
            self.assertEqual((g["passed"], g["valid"], g["unresolved"]), (1, 2, 1))

    def test_scope_includes_failed_attempt_and_referenced_prior_comment(self):
        ev = [
            {"id": f"comments:{n}", "parent": None, "review_id": None, "body": ""}
            for n in range(1, 6)
        ]
        ev[3]["body"] = "See #issuecomment-1"
        scope = scope_events(
            {"first_event_id": "comments:2", "last_event_id": "comments:4"}, ev
        )
        self.assertEqual(
            [(e["id"], e["scope"]) for e in scope],
            [
                ("comments:1", "linked"),
                ("comments:2", "window"),
                ("comments:3", "window"),
                ("comments:4", "window"),
            ],
        )

    def test_scrub_signed_urls_before_json_encoding(self):
        body = 'Download https://example.test/file?token=stub\n"quoted notes"'
        redacted = scrub_json(
            {
                "comments": [
                    {"body": body},
                    {"body": "Example http://[ADDRESS then continue"},
                ]
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "raw.json"
            save(file, redacted)
            self.assertEqual(
                read(file)["comments"][0]["body"],
                'Download https://example.test/file\n"quoted notes"',
            )
            self.assertEqual(
                read(file)["comments"][1]["body"],
                "Example http://[ADDRESS then continue",
            )

    def test_catalog_counts_only_merged_prs_against_limit(self):
        closed = {"number": 1, "state": "closed", "merged_at": None}
        merged = {"number": 2, "state": "closed", "merged_at": "date"}
        later = {"number": 3, "state": "closed", "merged_at": "date"}
        with patch(
            "src.github.gh", side_effect=[[closed] * 100, [merged, later]]
        ) as github:
            self.assertEqual(list(catalog("acme/bench", 1)), [merged])
        self.assertEqual(github.call_count, 2)

    def test_collection_rejects_unmerged_pr_before_downloading_discussion(self):
        pr = {"number": 1, "state": "closed", "merged_at": None, "merged": False}
        with (
            patch("src.github.gh", return_value=pr) as github,
            self.assertRaisesRegex(ValueError, "must be closed and merged"),
        ):
            collect(Path("unused"), "acme/bench", 1)
        github.assert_called_once()

    def test_task_catalog_groups_shared_and_renamed_task_paths_in_merge_order(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = "harbor-framework/terminal-bench-science"
            old = "tasks/life-sciences/biology/old/task.toml"
            new = "tasks/life-sciences/biology/new/task.toml"
            other = "tasks/life-sciences/biology/other/README.md"
            prs = [
                {
                    "number": 1,
                    "merged_at": "2026-08-10",
                    "title": "Rename",
                    "html_url": "second",
                },
                {
                    "number": 2,
                    "merged_at": "2026-08-09",
                    "title": "Original",
                    "html_url": "first",
                },
                {
                    "number": 3,
                    "merged_at": "2026-08-11",
                    "title": "agent timeout: uniform 8h across all tasks",
                    "html_url": "maintenance",
                },
            ]
            changed = {
                1: [{"filename": new, "previous_filename": old, "status": "renamed"}],
                2: [
                    {"filename": old, "status": "added"},
                    {"filename": other, "status": "modified"},
                ],
                3: [
                    {"filename": new, "status": "modified"},
                    {"filename": other, "status": "modified"},
                ],
            }
            with (
                patch("src.tasks.catalog", return_value=prs),
                patch(
                    "src.tasks.pages",
                    side_effect=lambda path: [changed[int(path.split("/")[-2])]],
                ),
            ):
                _, data = build_catalog(root, repo, 0)
            self.assertEqual(
                [task["directory"] for task in data["tasks"]], ["new", "other"]
            )
            self.assertEqual(
                [pr["number"] for pr in data["tasks"][0]["pull_requests"]], [2, 1]
            )
            self.assertEqual(
                data["tasks"][0]["pull_requests"][0]["task_path"], old.rsplit("/", 1)[0]
            )
            self.assertEqual(
                [pr["number"] for pr in data["tasks"][1]["pull_requests"]], [2]
            )

    def test_new_window_ids_distinguish_tasks_with_the_same_pr_endpoints(self):
        spec = {
            "pr_number": 1,
            "first_event_id": "first",
            "last_event_id": "last",
            "before_version": "a",
            "after_version": "b",
            "task_id": "example",
        }
        other = {**spec, "task_id": "other"}
        self.assertNotEqual(
            window_id(42, spec, schema_version=2),
            window_id(42, other, schema_version=2),
        )
        self.assertEqual(
            window_id(42, spec, schema_version=1),
            window_id(42, other, schema_version=1),
        )

    def test_replay_batch_reuses_completed_stages(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = "acme/bench"
            base = evidence_path(root, repo, 3)
            task = "tasks/life-sciences/biology/example"
            record = root / "data/repos/acme/bench/example/pr-3.json"
            save(
                root / "catalog.json",
                {
                    "repository": repo,
                    "tasks": [
                        {
                            "task_id": task,
                            "directory": "example",
                            "pull_requests": [
                                {
                                    "number": 3,
                                    "url": f"https://github.com/{repo}/pull/3",
                                    "merged_at": "date",
                                    "task_path": task,
                                }
                            ],
                        }
                    ],
                },
            )
            save(
                base / "inventory.json",
                {
                    "pr": {"number": 3, "state": "closed", "merged": True},
                },
            )
            save(
                record,
                {
                    "timeline_format": TIMELINE_FORMAT,
                    "status": "selected",
                    "windows": [{"spec": {"pr_number": 3}}],
                },
            )
            snap = base / "windows/example"
            save(snap / "manifest.json", {})
            calls = []

            def fake_extract(root, snapshot, mode, *args, **kwargs):
                self.assertEqual(snapshot, snap)
                calls.append(mode)
                dest = base / "extractions" / mode
                save(
                    dest / "run.json",
                    {
                        "status": "cards",
                        "model": "profile",
                        "effort": "high",
                    },
                )
                return dest

            summary = base / "pr-summary"
            save(summary / "run.json", {"kind": "skill"})
            model = Mock(model="profile", effort="high")
            with (
                patch("src.batch.Model", return_value=model),
                patch("src.batch.reusable", return_value=True),
                patch("src.batch.summarize", return_value=summary) as summarize,
                patch("src.batch.capture", return_value=snap) as capture,
                patch("src.batch.extract", side_effect=fake_extract),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                for _ in range(2):
                    batch(
                        root,
                        root / "catalog.json",
                        "acme/bench",
                        ["general-hardening", "statistical-inference"],
                        Mock(),
                        1,
                    )
            capture.assert_called_once()
            self.assertEqual(calls, ["statistical-inference"])
            self.assertEqual(summarize.call_count, 2)
            self.assertEqual(summarize.call_args.args[2], {snap})
            self.assertEqual(read(record)["status"], "finished")

    def test_resume_checks_prompts_budget_snapshot_and_published_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_reader_prompt(root)
            mode = "statistical-inference"
            writer = root / "prompts" / mode / "extract.md"
            writer.parent.mkdir()
            writer.write_text("write")
            model = Mock(model="model", effort="high")
            spec = {"repo": "harbor-framework/terminal-bench-science", "pr_number": 7}
            key = extraction_key("s", model, 4000, skill_prompts(root, mode))
            save(
                root / "run.json",
                {"input_key": key, "status": "cards", "cards": ["a.md"]},
            )
            save(
                root / "outputs/log" / mode / "pr-7/evidence.json",
                {"windows": [{"window_id": "w", "run": "run.json"}]},
            )

            def check(budget=4000, sid="s"):
                with patch(
                    "src.batch.verify",
                    return_value={"window": spec, "window_id": "w", "snapshot_id": sid},
                ):
                    return reusable(root, root, root / "run.json", model, budget)

            self.assertFalse(check())
            (root / "a.md").write_text("skill")
            self.assertTrue(check())
            self.assertFalse(check(4001))
            self.assertFalse(check(sid="s2"))
            writer.write_text("revised")
            self.assertFalse(check())

    def test_reject_duplicate_or_unsupported_skill(self):
        card = {
            "topic": "topic",
            "title": "one",
            "markdown": "body",
            "sources": ["comments:1"],
        }
        with self.assertRaises(ValueError):
            validate_cards([card], {"comments:1"})
        card["sources"] = ["diff:net:2"]
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            validate_cards([card, card], {"diff:net:2"})

    def test_binary_patch_has_no_text_hunk(self):
        patch = [
            "diff --git a/a b/a",
            "@@ -1 +1 @@",
            "-x",
            "+y",
            "diff --git a/blob b/blob",
            "GIT binary patch",
            "x",
        ]
        self.assertEqual(list(hunks(patch)), [("a/a b/a", "@@ -1 +1 @@\n-x\n+y")])


if __name__ == "__main__":
    unittest.main()
