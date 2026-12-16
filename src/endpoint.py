"""Build bounded evidence from the start and final state of a revision."""

import re
from pathlib import Path

from .files import dump, read, rows
from .github import discussion_text, events, flat

CONTEXT_BUDGET = 36000


def text_parts(text, limit):
    """Prefer paragraph or line boundaries and preserve all source text."""
    if limit < 1:
        raise ValueError("No space for source text")
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit) + 1
        cut = cut if cut >= limit // 2 else limit
        yield text[:cut]
        text = text[cut:]
    if text:
        yield text


def evidence_parts(entries, budget, common=(), *, item_budget=None):
    """Keep source IDs and repeat the small version context in each request."""
    prefix, fixed = pack(common, budget)
    room = budget - len(prefix) - 2
    if room < 500:
        raise ValueError("Evidence chunk budget is too small for the version context")
    body, used, size = [], {}, 0
    for key, label, source in entries:
        label = label[:350]
        offset = 1
        available = room - len(key) - len(label) - 30
        limit = min(item_budget, available) if item_budget else available
        for i, piece in enumerate(text_parts(source.strip(), limit), 1):
            ref = key if i == 1 else f"{key}@{i}"
            section = f"## [{ref}] {label}\n{piece}"
            if body and size + len(section) + 2 > room:
                yield "\n\n".join(filter(None, [prefix, *body])), {**fixed, **used}
                body, used, size = [], {}, 0
            body.append(section)
            used[ref] = [
                {
                    "label": label,
                    "start": offset,
                    "end": offset + max(0, len(piece.splitlines()) - 1),
                    "text": piece,
                }
            ]
            offset += piece.count("\n")
            size += len(section) + 2
    if body or prefix:
        yield "\n\n".join(filter(None, [prefix, *body])), {**fixed, **used}


def hunks(patch):
    name = None
    current = []
    for line in patch:
        line = line.rstrip("\r\n")
        if line.startswith(("diff --git ", "@@ ")):
            if current:
                yield name, "\n".join(current)
                current = []
            if line.startswith("diff --git "):
                name = line[11:]
            else:
                current = [line]
        elif current:
            current.append(line)
    if current:
        yield name, "\n".join(current)


def priority(name):
    path = Path(name.rsplit(" b/", 1)[-1])
    if path.name in {"instruction.md", "task.toml"}:
        return 0
    if path.stem.startswith(("generate", "verify", "test_")):
        return 1
    if path.name == "README.md" or path.stem.startswith("calibrate"):
        return 3
    return 2


def is_design_diff(label):
    path = Path(label.rsplit(" b/", 1)[-1])
    if path.suffix.lower() in {
        ".xml",
        ".csv",
        ".tsv",
        ".svg",
        ".lock",
        ".npy",
        ".npz",
        ".gz",
        ".zip",
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".tif",
        ".tiff",
        ".dcm",
        ".parquet",
        ".h5",
        ".h5ad",
        ".xlsx",
        ".bin",
        ".bam",
        ".rds",
        ".pkl",
        ".xz",
        ".wav",
    } or re.fullmatch(r"IM\d+", path.name):
        return False
    if path.suffix == ".json" and path.stem not in {
        "rules",
        "schema",
        "config",
        "metadata",
    }:
        return False
    if {"ground_truth", "reference", "calibration"} & set(
        path.parts
    ) or path.stem.startswith("calibrate"):
        return False
    return "authoring" not in path.parts or path.stem.startswith(("generate", "verify"))


def pack(entries, budget):
    parts = []
    used = {}
    size = 0
    for key, label, source in entries:
        text = source.strip()
        heading = f"## [{key}] {label}\n"
        room = budget - size - len(heading) - 2
        if key in {"window", "results"} and room < len(text):
            raise ValueError("Evidence budget too small for version and trial records")
        text = text[: max(0, room)]
        if text:
            parts.append(heading + text)
            size += len(heading) + len(text) + 2
            used[key] = [
                {
                    "label": label,
                    "start": 1,
                    "end": len(text.splitlines()),
                    "text": text,
                }
            ]
    return "\n\n".join(parts), used


def endpoint_entries(snapshot, manifest):
    spec = manifest["window"]
    discussion = rows(snapshot / "events.jsonl")
    fixed = [
        (
            "window",
            "Version endpoints",
            dump(
                {
                    k: spec.get(k)
                    for k in (
                        "task_id",
                        "before_version",
                        "after_version",
                        "version_basis",
                        "before_run_ids",
                        "after_run_ids",
                    )
                }
            ),
        ),
        (
            "results",
            "Comparable rollout records",
            dump(manifest["endpoint_results"]),
        ),
    ]
    task = spec.get("diff_task_path", spec.get("task_id", ""))
    roles = {
        key: role
        for field, role in (
            ("before_comment_ids", "diagnosis"),
            ("audit_ids", "audit"),
            ("decision_comment_ids", "decision"),
        )
        for key in spec.get(field, [])
    }
    notes = []
    for event in discussion:
        key = event["id"]
        if event.get("scope") == "linked" and key not in roles:
            continue
        if (
            event.get("path")
            and task.startswith(("tasks/", "lite/", "archive/"))
            and not event["path"].startswith(task + "/")
        ):
            continue
        body = discussion_text(event)
        if not body:
            continue
        actor = event.get("actor")
        speaker = (
            "author" if actor and actor == manifest.get("author") else "participant"
        )
        label = f"{roles.get(key, 'discussion')} · {speaker} {actor} · {event.get('time', '')}"
        if event.get("sha"):
            label += f" · review SHA {event['sha']}"
        notes.append((key, label, body))

    with (snapshot / "diffs/net.patch").open(errors="replace") as patch:
        changes = [
            (f"diff:net:{i}", name, body)
            for i, (name, body) in enumerate(hunks(patch), 1)
            if not task.startswith(("tasks/", "lite/", "archive/"))
            or any(f"{side}/{task}/" in name for side in ("a", "b"))
        ]
    changes.sort(key=lambda item: priority(item[1]))
    return fixed, notes, changes


def endpoint_parts(snapshot, manifest, budget=CONTEXT_BUDGET, *, item_budget=None):
    fixed, notes, changes = endpoint_entries(snapshot, manifest)
    support = snapshot / "diffs/support-files.json"
    assets = sorted(
        set(read(support) if support.is_file() else [])
        | {
            label.rsplit(" b/", 1)[-1]
            for _, label, _ in changes
            if not is_design_diff(label)
        }
    )
    changes = [change for change in changes if is_design_diff(change[1])]
    if assets:
        text = (
            f"{len(assets)} data, reference, or calibration files are represented by path only.\n"
            + "\n".join(assets)
        )
        fixed.append(("assets", "Changed support files", text[:1000]))
    return list(evidence_parts(notes + changes, budget, fixed, item_budget=item_budget))


def pr_entries(inventory, *, metadata_only=False, endpoints_only=False):
    pr = inventory["pr"]
    entries = [
        (
            "pr",
            "Merged PR and available revisions",
            dump(
                {
                    "number": pr["number"],
                    "title": pr["title"],
                    "head_sha": pr["head"]["sha"],
                    "merged_sha": pr.get("merge_commit_sha"),
                }
            ),
        ),
        (
            "pr:body",
            "Author's PR description",
            (pr.get("body") or "")[:2200] if endpoints_only else pr.get("body") or "",
        ),
    ]
    if metadata_only:
        return entries[:1]
    if endpoints_only:
        return entries
    for event in events(inventory):
        if body := discussion_text(event):
            entries.append(
                (
                    event["id"],
                    f"PR discussion · {event['actor']} · {event['time']}",
                    body,
                )
            )
    changes = []
    for index, file in enumerate(flat(inventory["pages"]["files"]), 1):
        if file.get("patch") and is_design_diff(file["filename"]):
            changes.append((f"diff:pr:{index}", file["filename"], file["patch"]))
    changes.sort(key=lambda item: priority(item[1]))
    return entries + changes
