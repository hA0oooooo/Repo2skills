import re
import subprocess
import tempfile
from pathlib import Path

from .endpoint import is_design_diff
from .files import digest, dump, evidence_path, lines, save, window_id, write
from .github import (
    events,
    flat,
    pages,
    repository,
    require_merged,
    scrub,
    timeline_order,
)
from .windows import reported_version, summaries, trials


def git(db, *args):
    result = subprocess.run(
        ["git", "--git-dir=" + str(db), *args], check=False, capture_output=True
    )
    if result.returncode:
        raise RuntimeError("git: " + result.stderr.decode(errors="replace")[-500:])
    return result.stdout


def repo_objects(root, repo, shas):
    db = root / ".cache/git" / (repository(repo) + ".git")
    if not (db / "HEAD").exists():
        db.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--bare", "-q", str(db)], check=True)
        git(db, "remote", "add", "origin", "https://github.com/" + repo + ".git")
        git(db, "config", "remote.origin.promisor", "true")
        git(db, "config", "remote.origin.partialclonefilter", "blob:none")
    missing = [
        s
        for s in sorted(shas)
        if subprocess.run(
            [
                "git",
                "--no-lazy-fetch",
                "--git-dir=" + str(db),
                "cat-file",
                "-e",
                s + "^{commit}",
            ],
            check=False,
            capture_output=True,
        ).returncode
    ]
    if missing:
        git(
            db,
            "fetch",
            "--no-tags",
            "--depth=1",
            "--filter=blob:none",
            "origin",
            *missing,
        )
    return db


def net_diff(root, repo, old, new, task):
    db = repo_objects(root, repo, {old, new})
    paths = (
        [task + "/"]
        if task and task.startswith(("tasks/", "archive/", "lite/"))
        else []
    )
    raw = git(
        db,
        "--literal-pathspecs",
        "diff",
        "--no-renames",
        "--name-only",
        "-z",
        old,
        new,
        "--",
        *paths,
    )
    changed = [name.decode() for name in raw.split(b"\0") if name]
    code = [name for name in changed if is_design_diff(name)]
    omitted = sorted(set(changed) - set(code))
    if not code:
        return b"", omitted
    return git(
        db,
        "--literal-pathspecs",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--full-index",
        "-M",
        old,
        new,
        "--",
        *code,
    ), omitted


def resolve(spec, inv):
    if (
        spec.get("repo", inv["repo"]) != inv["repo"]
        or spec.get("pr_number", inv["pr"]["number"]) != inv["pr"]["number"]
    ):
        raise ValueError("Window and inventory identify different PRs")
    commits = [c["sha"] for c in flat(inv["pages"]["commits"])]
    resolved = {**spec, "repo": inv["repo"], "pr_number": inv["pr"]["number"]}
    for key in ("before_version", "after_version"):
        prefix = spec[key]
        matches = [
            sha
            for sha in commits
            if re.fullmatch("[0-9a-f]{7,40}", prefix) and sha.startswith(prefix)
        ]
        if len(matches) != 1:
            raise ValueError(f"{key} does not identify one PR commit")
        resolved[key] = matches[0]
    if resolved["before_version"] == resolved["after_version"]:
        raise ValueError("Window requires distinct revisions")
    return resolved


def scope_events(spec, all_events):
    ids = [e["id"] for e in all_events]
    first, last = (ids.index(spec[k]) for k in ("first_event_id", "last_event_id"))
    if first > last:
        raise ValueError("Reversed discussion boundaries")
    inside = all_events[first : last + 1]
    wanted = {
        v
        for k in (
            "before_run_ids",
            "after_run_ids",
            "before_comment_ids",
            "decision_comment_ids",
            "audit_ids",
        )
        for v in spec.get(k, [])
    }
    if not wanted <= set(ids):
        raise ValueError(
            "Window references unknown evidence IDs: " + str(wanted - set(ids))
        )
    for e in inside:
        if e["parent"]:
            wanted.add(e["parent"])
        if e["review_id"]:
            wanted.add("reviews:" + str(e["review_id"]))
        for num in re.findall(r"#issuecomment-(\d+)", e["body"]):
            wanted.add("comments:" + num)
    within = set(ids[first : last + 1])
    return [
        dict(e, scope="window" if e["id"] in within else "linked")
        for e in all_events
        if e["id"] in within | wanted
    ]


def capture(root, inv, spec):
    require_merged(inv["pr"])
    spec = resolve(spec, inv)
    repo = inv["repo"]
    old, new = (spec[k] for k in ("before_version", "after_version"))
    compare = pages(f"repos/{repo}/compare/{old}...{new}")
    if compare[0]["status"] != "ahead" or compare[0]["merge_base_commit"]["sha"] != old:
        raise ValueError("End revision does not descend from the start revision")
    commits = [c for page in compare for c in page["commits"]]
    if len(commits) != compare[0]["total_commits"]:
        raise ValueError("Incomplete commit history")
    discussion = {e["id"]: e for e in events(inv)}
    activity = flat(inv["pages"].get("timeline", []))
    order = timeline_order(list(discussion.values()), commits, activity)
    ev = scope_events(spec, [discussion[k] for k in order if k in discussion])
    info = {e["id"]: e for e in ev}
    endpoint_groups = []
    task = spec.get("task_id")
    task_labels = {task, Path(task).name} if task else set()
    for k, version in (("before_run_ids", old), ("after_run_ids", new)):
        ids = spec[k]
        for event_id in ids:
            reported = reported_version(info[event_id]["body"])
            if reported and not version.startswith(reported):
                raise ValueError(f"Trial report {event_id} refers to another revision")
        if not ids:
            raise ValueError(f"No {k}")
        endpoint_groups.append(
            summaries(
                [
                    r
                    for i in ids
                    for r in trials(info[i])
                    if not task_labels or not r["task"] or r["task"] in task_labels
                ]
            )
        )
    if set(spec["before_run_ids"]) & set(spec["after_run_ids"]):
        raise ValueError("One batch cannot stand for both revisions")
    keys = [
        {
            (g["model"], g["agent"], g["settings"])
            for g in group
            if g["kind"] == "regular" and g["valid"]
        }
        for group in endpoint_groups
    ]
    if not keys[0] & keys[1]:
        raise ValueError("No matching valid model, agent and settings at the endpoints")
    repo_id = inv["pr"]["base"]["repo"]["id"]
    schema_version = 3
    wid = window_id(repo_id, spec, schema_version=schema_version)
    parent = evidence_path(root, repo, spec["pr_number"]) / "windows" / wid
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        path = Path(tmp) / "snapshot"
        path.mkdir()
        ids = set(info)
        for e in ev:
            e["body"] = scrub(e["body"])
        lines(path / "events.jsonl", ev)
        save(
            path / "timeline.json",
            {
                "source": "github" if activity else "timestamp",
                "order": [
                    key for key in order if key in ids or key.startswith("commit:")
                ],
            },
        )
        rr = [r for e in ev for r in trials(e)]
        lines(path / "runs.jsonl", rr)
        lines(
            path / "commits.jsonl",
            (
                {
                    "sha": c["sha"],
                    "time": c["commit"]["committer"]["date"],
                    "message": scrub(c["commit"]["message"]),
                }
                for c in commits
            ),
        )
        patch, omitted = net_diff(
            root, repo, old, new, spec.get("diff_task_path", task)
        )
        write(path / "diffs/net.patch", patch)
        save(path / "diffs/support-files.json", omitted)
        files = {
            f.relative_to(path).as_posix(): digest(f.read_bytes())
            for f in sorted(path.rglob("*"))
            if f.is_file()
        }
        sid = digest(dump([files, spec]).encode())[:20]
        manifest = {
            "schema_version": schema_version,
            "window_id": wid,
            "snapshot_id": sid,
            "window": spec,
            "repo_id": repo_id,
            "url": inv["pr"]["html_url"],
            "author": (inv["pr"].get("user") or {}).get("login"),
            "fetched_at": inv["fetched_at"],
            "coverage": {
                "discussion": "public records visible at fetch time, latest body",
                "run_artifacts": "GitHub-published results; external trial links are references",
                "code": "net task-design diff; support data and binary changes by path only",
            },
            "endpoints": inv["endpoints"],
            "endpoint_results": dict(zip(("before", "after"), endpoint_groups)),
            "counts": {
                "events": sum(e["scope"] == "window" for e in ev),
                "linked": sum(e["scope"] == "linked" for e in ev),
                "commits": len(commits),
                "run_records": len(rr),
            },
            "files": files,
            "status": "complete",
        }
        save(path / "manifest.json", manifest)
        dest = parent / sid
        if not dest.exists():
            try:
                path.rename(dest)
            except OSError:
                if not dest.is_dir():
                    raise
        return dest
