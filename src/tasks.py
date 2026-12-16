"""The processing catalog and the per-task PR records."""

import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .files import DEFAULT_REPO, digest, evidence_path, pr_path, read, repo_path, save
from .github import catalog, flat, pages, task_root
from .windows import TIMELINE_FORMAT

# Repository-wide TB-Science maintenance uses the same change across task packages.
SHARED_MAINTENANCE = re.compile(
    r"^(?:ci:|ctrf:|task\.toml:|check-task-fields:|agent timeout:|"
    r"declare verifier resources\b|restore remaining verifier and build timeouts\b|"
    r"bring \d+ merged task readmes\b|instruction\.md: drop markdown headings\b|"
    r"pin the lean/uv build toolchains\b)",
    re.IGNORECASE,
)


def catalog_path(root, repo):
    return repo_path(root / "data", repo) / "catalog.json"


def local_directory(task_id):
    return re.sub(r"[^\w.-]+", "-", task_id.rsplit("/", 1)[-1]).strip(".-") or "task"


def build_catalog(root, repo, limit):
    dest = catalog_path(root, repo)
    old = read(dest) if dest.exists() else {}
    groups = defaultdict(list)

    def fetch(pr):
        cached = evidence_path(root, repo, pr["number"]) / "inventory.json"
        changed = (
            read(cached)["pages"]["files"]
            if cached.is_file()
            else pages(f"repos/{repo}/pulls/{pr['number']}/files")
        )
        files = flat(changed)
        paths = {path for f in files if (path := task_root(f["filename"]))}
        renames = {}
        for f in files:
            if f["status"] == "renamed" and Path(f["filename"]).name in {
                "task.toml",
                "instruction.md",
            }:
                before = task_root(f["previous_filename"])
                after = task_root(f["filename"])
                if before and after and before != after:
                    renames[before] = after
        return pr, paths, renames

    aliases = {}
    merged = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for pr, paths, renames in pool.map(fetch, catalog(repo, limit)):
            item = {
                "number": pr["number"],
                "url": pr["html_url"],
                "title": pr["title"],
                "merged_at": pr["merged_at"],
            }
            merged.append(item)
            if (
                repo.lower() == DEFAULT_REPO
                and len(paths) > 1
                and SHARED_MAINTENANCE.search(pr["title"])
            ):
                continue
            aliases.update(renames)
            if not paths and repo.lower() != DEFAULT_REPO:
                paths = {"pull-requests"}
            for task_path in paths:
                groups[task_path].append({**item, "task_path": task_path})

    grouped = defaultdict(dict)
    for original, prs in groups.items():
        task_id = original
        seen = set()
        while task_id in aliases and task_id not in seen:
            seen.add(task_id)
            task_id = aliases[task_id]
        for pr in prs:
            known = grouped[task_id].get(pr["number"])
            if known is None or original == task_id:
                grouped[task_id][pr["number"]] = pr

    previous = {
        t["task_id"]: t["directory"]
        for t in (old.get("tasks", []) if isinstance(old, dict) else [])
    }
    counts = Counter(local_directory(task) for task in grouped)
    used = set(previous.values())
    tasks = []
    for task_id, prs in sorted(grouped.items()):
        name = local_directory(task_id)
        if task_id in previous:
            name = previous[task_id]
        elif counts[name] > 1 or name in used or name in {"repos", "_evidence"}:
            name += "-" + digest(task_id.encode())[:8]
        tasks.append(
            {
                "task_id": task_id,
                "directory": name,
                "pull_requests": sorted(
                    prs.values(), key=lambda p: (p["merged_at"], p["number"])
                ),
            }
        )
    data = {"repository": repo, "merged_pull_requests": merged, "tasks": tasks}
    save(dest, data)
    return dest, data


def pr_records(root, repo, number):
    path = catalog_path(root, repo)
    if path.exists():
        data = read(path)
        if isinstance(data, dict):
            return [
                (task, pr)
                for task in data["tasks"]
                for pr in task["pull_requests"]
                if pr["number"] == number
            ]
    return []


def record_path(root, repo, task, number):
    directory = task["directory"]
    if (
        not re.fullmatch(r"[\w.-]+", directory)
        or directory.startswith(".")
        or directory
        in {
            "repos",
            "_evidence",
        }
    ):
        raise ValueError(f"Invalid task directory: {directory}")
    filename = pr_path(root / "data", repo, number).name + ".json"
    return repo_path(root / "data", repo) / directory / filename


def record_pr(root, repo, task, item):
    dest = record_path(root, repo, task, item["number"])
    if dest.exists():
        return dest, read(dest)
    source = evidence_path(root, repo, item["number"])
    return dest, {
        "repository": repo,
        "task_id": task["task_id"],
        "task_path": item["task_path"],
        "pr": {key: item[key] for key in ("number", "url", "title", "merged_at")},
        "inventory": (source / "inventory.json").relative_to(root).as_posix(),
        "timeline": (source / "index.json").relative_to(root).as_posix(),
        "timeline_format": TIMELINE_FORMAT,
        "windows": [],
    }


def add_window(record, spec):
    def bounds(window):
        return tuple(
            window.get(field)
            for field in (
                "before_version",
                "after_version",
                "before_run_ids",
                "after_run_ids",
            )
        )

    for step in record["windows"]:
        if bounds(step["spec"]) == bounds(spec):
            return step
    step = {"spec": spec}
    record["windows"].append(step)
    return step


def manual_records(root, repo, inventory, paths):
    pr = inventory["pr"]
    number = pr["number"]
    return pr_records(root, repo, number) or [
        (
            {"task_id": path, "directory": local_directory(path)},
            {
                "number": number,
                "url": pr["html_url"],
                "title": pr["title"],
                "merged_at": pr["merged_at"],
                "task_path": path,
            },
        )
        for path in (
            paths or (["pull-requests"] if repo.lower() != DEFAULT_REPO else [])
        )
    ]


def update_window(root, spec, **fields):
    repo = spec["repo"]
    source = evidence_path(root, repo, spec["pr_number"])
    inventory = source / "inventory.json"
    if not inventory.exists():
        return
    focus = spec.get("task_id")
    pairs = manual_records(root, repo, read(inventory), [focus] if focus else [])
    for task, item in pairs:
        if focus is not None and focus not in {
            item["task_path"],
            Path(item["task_path"]).name,
        }:
            continue
        if focus is None and len(pairs) != 1:
            continue
        path, record = record_pr(root, repo, task, item)
        step = add_window(record, spec)
        if "snapshot" in fields and step.get("snapshot") != fields["snapshot"]:
            step["spec"] = spec
            step["snapshot"] = fields["snapshot"]
            step.pop("runs", None)
        if "run" in fields:
            mode, run = fields["run"]
            step.setdefault("runs", {})[mode] = run
        if record.get("status") in {None, "discovered", "no_windows"}:
            record["status"] = "selected"
        save(path, record)
