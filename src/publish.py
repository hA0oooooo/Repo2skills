"""Publish Markdown skills and keep their source references in a separate index."""

import fcntl
import re
from collections import defaultdict
from pathlib import Path

from .files import evidence_path, pr_path, read, rows, save, write


def filename(label):
    name = re.sub(r"[^\w-]+", "-", label.strip()).strip("-_")[:72].rstrip("-")
    if not name:
        raise ValueError("Missing filename keyword")
    return name + ".md"


def source_locations(spans):
    return [
        {field: span[field] for field in ("label", "start", "end") if field in span}
        for span in spans
    ]


def window_record(root, snapshot, manifest, dest, result, excerpts):
    spec = manifest["window"]
    roles = defaultdict(list)
    for role, field in (
        ("diagnosis", "before_comment_ids"),
        ("audit", "audit_ids"),
        ("decision", "decision_comment_ids"),
        ("before_result", "before_run_ids"),
        ("after_result", "after_run_ids"),
    ):
        for key in spec.get(field, []):
            roles[key].append(role)
    cited = {key for card in result.get("cards", []) for key in card["sources"]}
    events = {key.partition("@")[0] for key in cited}
    return {
        "window_id": manifest["window_id"],
        "snapshot_id": manifest["snapshot_id"],
        "snapshot_schema": manifest.get("schema_version", 1),
        "status": result["status"],
        "reason": result.get("reason"),
        "spec": spec,
        "events": [
            {
                **{field: e[field] for field in ("id", "actor", "time", "url")},
                "roles": roles.get(e["id"], []),
            }
            for e in rows(snapshot / "events.jsonl")
            if e["id"] in roles or e["id"] in events
        ],
        "sources": {
            key: source_locations(excerpts[key])
            for key in sorted(cited)
            if key in excerpts
        },
        "rollout": manifest["endpoint_results"],
        "snapshot": snapshot.relative_to(root).as_posix(),
        "net_patch": (snapshot / "diffs/net.patch").relative_to(root).as_posix(),
        "run": (dest / "run.json").relative_to(root).as_posix(),
    }


def publish(root, manifest, mode, record, cards):
    spec = manifest["window"]
    repo, number = spec["repo"], spec["pr_number"]
    out = pr_path(root / "outputs" / mode, repo, number)
    log_path = pr_path(root / "outputs/log" / mode, repo, number) / "evidence.json"
    lock_path = evidence_path(root, repo, number) / "extractions" / f"{mode}.lock"
    window = manifest["window_id"]
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        log = read(log_path) if log_path.exists() else {"windows": [], "skills": []}
        windows = {item["window_id"]: item for item in log["windows"]}
        replaced = {window}
        # A missing topic file may contain actions from several windows.
        # Invalidate all affected receipts before recreating it.
        replaced.update(
            skill["window_id"]
            for skill in log["skills"]
            if not (out / skill["file"]).is_file()
        )
        if record["snapshot_schema"] >= 2:
            replaced.update(
                wid
                for wid, item in windows.items()
                if item.get("snapshot_schema", 1) < 2 and item["spec"] == spec
            )
        windows = {wid: item for wid, item in windows.items() if wid not in replaced}
        windows[window] = record

        sections = defaultdict(list)
        originals = {}
        for skill in log["skills"]:
            if skill["window_id"] in replaced:
                continue
            name = skill["file"]
            if name not in originals:
                originals[name] = (out / name).read_text().splitlines()
            text = originals[name]
            start, end = skill["lines"]
            block = "\n".join(text[start - 1 : end])
            if not block.startswith("## " + skill["title"] + "\n") or end > len(text):
                raise ValueError(f"Skill index does not match {name}")
            sections[name].append((skill, block))

        current = set()
        for card in cards:
            name = filename(card["topic"])
            title = card["title"].strip()
            sections[name].append(
                (
                    {
                        "file": name,
                        "title": title,
                        "window_id": window,
                        "sources": card["sources"],
                        **({"kind": card["kind"]} if "kind" in card else {}),
                    },
                    f"## {title}\n\n{card['markdown'].strip()}",
                )
            )
            current.add(name)

        skills = []
        for name, blocks in sections.items():
            text = [f"# {Path(name).stem}"]
            for skill, block in blocks:
                text.append("")
                start = len(text) + 1
                text.extend(block.splitlines())
                skills.append({**skill, "lines": [start, len(text)]})
            write(out / name, "\n".join(text) + "\n")
        for name in {skill["file"] for skill in log["skills"]} - sections.keys():
            (out / name).unlink(missing_ok=True)
        save(
            log_path,
            {
                "repo": repo,
                "pr_number": number,
                "mode": mode,
                "windows": [windows[k] for k in sorted(windows)],
                "skills": skills,
            },
        )
        return [(out / name).relative_to(root).as_posix() for name in sorted(current)]
