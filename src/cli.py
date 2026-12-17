import argparse
from pathlib import Path

from .archive import capture
from .batch import batch
from .discovery import discover
from .endpoint import CONTEXT_BUDGET
from .extract import MODES, extract, verify
from .files import DEFAULT_REPO, dump, evidence_path, read
from .github import collect, repository
from .index import build_index
from .llm import Model
from .pr_summary import pr_snapshots, summarize
from .supplement import supplement
from .tasks import build_catalog, update_window


def main(root):
    parser = argparse.ArgumentParser(prog="repo2skills")
    cmds = parser.add_subparsers(dest="cmd", required=True)
    cmds.add_parser("index", help="verify and index complete TB-Science outputs")
    extra = cmds.add_parser(
        "supplement", help="add statistical skills from merged task designs"
    )
    extra.add_argument("--workers", type=int, default=1)
    listing = cmds.add_parser(
        "catalog", help="group merged PRs by task and sort revisions by merge time"
    )
    listing.add_argument("--repo", default=DEFAULT_REPO)
    listing.add_argument("--limit", type=int, default=0, help="0 means all merged PRs")
    d = cmds.add_parser(
        "discover", help="collect a PR and optionally select biology windows"
    )
    d.add_argument("--repo", default=DEFAULT_REPO)
    d.add_argument("--pr", type=int, required=True)
    d.add_argument("--cached", action="store_true")
    d.add_argument(
        "--select", action="store_true", help="use configured model to select windows"
    )
    c = cmds.add_parser(
        "capture", help="archive one window by spec and cached discovery"
    )
    c.add_argument("spec", type=Path)
    c.add_argument("--index", type=int, default=0, help="index in a windows array")
    v = cmds.add_parser("verify", help="verify an archived snapshot offline")
    v.add_argument("snapshot", type=Path)
    e = cmds.add_parser("extract", help="extract skills or inspect reading block sizes")
    e.add_argument("snapshot", type=Path)
    e.add_argument("--mode", choices=(*MODES, "both"), default="both")
    e.add_argument("--context-only", action="store_true")
    e.add_argument(
        "--budget", type=int, default=CONTEXT_BUDGET, help="maximum context characters"
    )
    g = cmds.add_parser("summarize", help="write one general summary for a merged PR")
    g.add_argument("--repo", default=DEFAULT_REPO)
    g.add_argument("--pr", required=True, type=int)
    g.add_argument("--budget", type=int, default=CONTEXT_BUDGET)
    g.add_argument("--context-only", action="store_true")
    b = cmds.add_parser(
        "batch", help="process a reviewed PR catalog with resumable receipts"
    )
    b.add_argument("catalog", type=Path)
    b.add_argument("--repo", default=DEFAULT_REPO)
    b.add_argument("--mode", choices=(*MODES, "both"), default="both")
    b.add_argument("--limit", type=int, default=0)
    b.add_argument("--budget", type=int, default=CONTEXT_BUDGET)
    args = parser.parse_args()
    try:
        if args.cmd == "supplement":
            supplement(root, args.workers)
        elif args.cmd == "index":
            print(build_index(root))
        elif args.cmd == "catalog":
            dest, catalog = build_catalog(root, repository(args.repo), args.limit)
            print(
                f"{dest} ({len(catalog['tasks'])} tasks, {len(catalog['merged_pull_requests'])} merged PRs)"
            )
        elif args.cmd == "summarize":
            repo = repository(args.repo)
            path = evidence_path(root, repo, args.pr) / "inventory.json"
            inventory = read(path) if path.exists() else collect(root, repo, args.pr)
            run = summarize(
                root,
                inventory,
                pr_snapshots(root, inventory),
                None if args.context_only else Model(root),
                args.budget,
                args.context_only,
            )
            print(run)
        elif args.cmd == "batch":
            batch(
                root,
                args.catalog,
                args.repo,
                MODES if args.mode == "both" else [args.mode],
                discover,
                args.limit,
                args.budget,
            )
        elif args.cmd == "discover":
            discover(root, args)
        elif args.cmd == "capture":
            spec = read(args.spec)
            if "windows" in spec:
                entry = spec["windows"][args.index]
                spec = entry.get("spec", entry)
            repo = repository(spec["repo"])
            inv = read(evidence_path(root, repo, spec["pr_number"]) / "inventory.json")
            snapshot = capture(root, inv, spec)
            update_window(root, spec, snapshot=snapshot.relative_to(root).as_posix())
            print(snapshot)
        elif args.cmd == "verify":
            m = verify(args.snapshot)
            print(dump({k: m[k] for k in ("snapshot_id", "counts", "status")}))
        elif args.cmd == "extract":
            model = None if args.context_only else Model(root)
            cache = {}
            for mode in MODES if args.mode == "both" else [args.mode]:
                run = extract(
                    root,
                    args.snapshot,
                    mode,
                    model,
                    args.budget,
                    args.context_only,
                    cache,
                )
                if not args.context_only and mode == "statistical-inference":
                    spec = read(args.snapshot / "manifest.json")["window"]
                    update_window(
                        root,
                        spec,
                        snapshot=args.snapshot.absolute().relative_to(root).as_posix(),
                        run=(mode, run.relative_to(root).as_posix()),
                    )
                print(run, flush=True)
    except (ValueError, RuntimeError, KeyError, OSError, IndexError) as err:
        parser.exit(1, f"{parser.prog}: {err}\n")
