import argparse
from collections import defaultdict
from pathlib import Path

from .archive import capture
from .endpoint import CONTEXT_BUDGET
from .extract import extract, extraction_key, verify
from .files import evidence_path, pr_path, read, save
from .github import collect, repository, require_merged
from .llm import Model
from .pr_summary import METADATA_ONLY_TASKS, summarize
from .skill_evidence import skill_prompts
from .tasks import record_path
from .windows import TIMELINE_FORMAT


def reusable(root, snapshot, receipt, model, budget):
    if not receipt.is_file():
        return False
    run = read(receipt)
    if run.get("status") not in {"cards", "skip"}:
        return False
    manifest = verify(snapshot)
    mode = "statistical-inference"
    spec = manifest["window"]
    key = extraction_key(
        manifest["snapshot_id"], model, budget, skill_prompts(root, mode)
    )
    log = (
        pr_path(root / "outputs/log" / mode, spec["repo"], spec["pr_number"])
        / "evidence.json"
    )
    if run.get("input_key") != key or not log.is_file():
        return False
    index = read(log)
    if not any(
        w["window_id"] == manifest["window_id"] and root / w["run"] == receipt
        for w in index["windows"]
    ):
        return False
    return run["status"] == "skip" or (
        bool(run.get("cards")) and all((root / file).is_file() for file in run["cards"])
    )


def process_task(root, repo, pr, task, inventory, discover, model, budget, cache):
    number = pr["number"]
    path = record_path(root, repo, task, number)
    record = read(path) if path.exists() else {}
    if record.get("timeline_format") != TIMELINE_FORMAT or record.get("status") in {
        None,
        "discovered",
    }:
        discover(
            root,
            argparse.Namespace(repo=repo, pr=number, select=True, cached=True),
            (task, pr),
        )
        record = read(path)
    if not record["windows"]:
        return set()
    snapshots = set()
    incomplete = False
    try:
        for step in record["windows"]:
            snapshot = step.get("snapshot")
            if not snapshot or not (root / snapshot / "manifest.json").exists():
                snapshot = (
                    capture(root, inventory, step["spec"]).relative_to(root).as_posix()
                )
                step.update(snapshot=snapshot, runs={})
                save(path, record)
            snapshots.add(root / snapshot)
            runs = step.setdefault("runs", {})
            mode = "statistical-inference"
            if mode in runs:
                receipt = root / runs[mode] / "run.json"
                if reusable(root, root / snapshot, receipt, model, budget):
                    continue
            result = extract(root, root / snapshot, mode, model, budget, cache=cache)
            runs[mode] = result.relative_to(root).as_posix()
            incomplete |= read(result / "run.json")["status"] == "needs_evidence"
            save(path, record)
        record.update(status="needs_evidence" if incomplete else "finished", error=None)
        save(path, record)
    except (ValueError, KeyError, RuntimeError, OSError) as error:
        record.update(status="failed", error=str(error))
        save(path, record)
        raise
    return snapshots


def batch(root, catalog_path, repo, modes, discover, limit, budget=CONTEXT_BUDGET):
    repo = repository(repo)
    catalog = read(catalog_path)
    if not isinstance(catalog, dict) or catalog.get("repository") != repo:
        raise ValueError(
            "Expected this repository's task catalog. Run catalog to rebuild it."
        )
    members = defaultdict(list)
    queue = {}
    for task in catalog["tasks"]:
        for pr in task["pull_requests"]:
            queue[pr["number"]] = pr
            members[pr["number"]].append((task, pr))
    if "general-hardening" in modes:
        for pr in catalog.get("merged_pull_requests", []):
            queue.setdefault(pr["number"], pr)

    failures = []
    model = Model(root)
    for pr in list(queue.values())[: limit or None]:
        number = pr["number"]
        if (
            not pr["merged_at"]
            or pr["url"] != f"https://github.com/{repo}/pull/{number}"
        ):
            raise ValueError(
                "Catalog must contain merged PRs from the requested repository"
            )
        path = evidence_path(root, repo, number) / "inventory.json"
        snapshots = set()
        cache = {}
        try:
            inventory = read(path) if path.is_file() else collect(root, repo, number)
            require_merged(inventory["pr"])
        except (ValueError, KeyError, RuntimeError, OSError) as error:
            failures.append((number, "collection"))
            print(f"PR {number}: {error}", flush=True)
            continue
        failed_task = False
        for task, item in members[number]:
            if Path(item["task_path"]).name in METADATA_ONLY_TASKS:
                continue
            if "statistical-inference" in modes:
                try:
                    snapshots.update(
                        process_task(
                            root,
                            repo,
                            item,
                            task,
                            inventory,
                            discover,
                            model,
                            budget,
                            cache,
                        )
                    )
                except (ValueError, KeyError, RuntimeError, OSError) as error:
                    failed_task = True
                    failures.append((number, task["task_id"]))
                    print(f"PR {number} {task['task_id']}: {error}", flush=True)
            path = record_path(root, repo, task, number)
            if path.is_file():
                snapshots.update(
                    root / w["snapshot"]
                    for w in read(path)["windows"]
                    if w.get("snapshot")
                    and (root / w["snapshot"] / "manifest.json").is_file()
                )
        # Do not summarize partial snapshots or send a failed block twice.
        if "general-hardening" in modes and not failed_task:
            try:
                result = summarize(
                    root, inventory, snapshots, model, budget, cache=cache
                )
                print(f"PR {number}: {read(result / 'run.json')['kind']}", flush=True)
            except (ValueError, KeyError, RuntimeError, OSError) as error:
                failures.append((number, "general-hardening"))
                print(f"PR {number}: {error}", flush=True)
    if failures:
        raise RuntimeError(f"Check records for {failures}")
