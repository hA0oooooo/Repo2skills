import json
import re
from collections import defaultdict
from pathlib import PurePosixPath

from .endpoint import text_parts
from .github import events, flat, timeline_order

TIMELINE_FORMAT = 4
SELECTION_BUDGET = 36000


def reported_version(body):
    match = re.search(r"Ran against PR head\s+<code>([0-9a-f]{7,40})</code>", body)
    return match[1] if match else None


def trials(event):
    body = event["body"]
    heading = re.search(r"^##\s+.*?Agent Trial Results", body, re.MULTILINE)
    if not heading:
        return []
    label = heading.group().lower()
    kind = "regular"
    if "cheating" in label:
        kind = "cheat"
    elif "hinted" in label:
        kind = "hinted"
    records = []
    task = None
    for line in body[heading.end() :].splitlines():
        if (match := re.match(r"^#### `([^`]+)`", line)) or (
            match := re.match(
                r"^<sub><code>((?:tasks|lite|archive)/[^<]+)</code></sub>$", line
            )
        ):
            task = match[1]
        cells = [v.strip() for v in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        names = re.match(r"`([^`]*)`\s*\(`([^`]+)`\)", cells[0])
        total = re.search(r"\*\*(\d+)/(\d+)\*\*", line)
        if not names:
            continue
        model, agent = names.groups()
        trial_kind = "oracle" if agent.lower() in {"oracle", "nop"} else kind
        config = re.findall(r"`([^`]+=[^`]+)`", cells[0])
        row = {
            "event": event["id"],
            "url": event["url"],
            "model": model,
            "agent": agent,
            "settings": config,
            "kind": trial_kind,
            "task": task,
        }
        job = re.search(r"https://[^ )]+/jobs/([\w-]+)", line)
        run_id = (
            job[1]
            if job
            else "/".join((event["id"], task or "", agent, model, *config))
        )
        states = [re.search("[✅❌⚠]", c) for c in cells[1:]]
        states = [m[0] for m in states if m]
        if states and (not total or len(states) == int(total[2])):
            for i, mark in enumerate(states, 1):
                records.append(
                    {
                        **row,
                        "id": f"{run_id}/{i}",
                        "granularity": "trial",
                        "result": {"✅": "pass", "❌": "fail", "⚠": "unresolved"}[mark],
                    }
                )
        elif total:
            records.append(
                {
                    **row,
                    "id": run_id,
                    "granularity": "batch",
                    "reported_pass": int(total[1]),
                    "reported_total": int(total[2]),
                    "result": "aggregate_unverified",
                }
            )
    return records


def summaries(records):
    groups = {}
    seen = set()
    for r in records:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        key = (
            r["event"],
            r["model"],
            r["agent"],
            tuple(sorted(r["settings"])),
            r["kind"],
            r.get("task"),
        )
        group = groups.setdefault(
            key,
            {
                "event": key[0],
                "model": key[1],
                "agent": key[2],
                "settings": key[3],
                "kind": key[4],
                "task": key[5],
                "passed": 0,
                "valid": 0,
                "unresolved": 0,
            },
        )
        status = r["result"]
        if status in {"pass", "fail"}:
            group["valid"] += 1
            group["passed"] += int(status == "pass")
        else:
            group["unresolved"] += r.get("reported_total", 1)
    return list(groups.values())


def brief(inv):
    discussion = events(inv)
    commits = flat(inv["pages"]["commits"])
    activity = flat(inv["pages"].get("timeline", []))
    order = timeline_order(discussion, commits, activity)
    author = (inv["pr"].get("user") or {}).get("login")
    entries = {}
    for e in discussion:
        body = re.sub("<!--.*?-->", "", e["body"], flags=re.DOTALL).strip()
        runs = summaries(trials(e))
        reported = reported_version(body)
        entries[e["id"]] = {
            "id": e["id"],
            "kind": e["kind"],
            "time": e["time"],
            "actor": e["actor"],
            "excerpt": body if not (e["actor"] or "").endswith("[bot]") else body[:700],
            "runs": runs,
            **({"reported_sha": reported} if runs and reported else {}),
            **{k: e[k] for k in ("sha", "path", "parent", "review_id") if e[k]},
        }
    for c in commits:
        key = "commit:" + c["sha"]
        entries[key] = {
            "id": key,
            "kind": "commit",
            "sha": c["sha"],
            "time": c["commit"]["committer"]["date"],
            "message": c["commit"]["message"].splitlines()[0],
        }
    return {
        "repo": inv["repo"],
        "pr_number": inv["pr"]["number"],
        "title": inv["pr"]["title"],
        "author": author,
        "timeline_format": TIMELINE_FORMAT,
        "timeline_source": "github" if activity else "timestamp",
        "timeline": [entries[key] for key in order],
        "files": [x["filename"] for x in flat(inv["pages"]["files"])],
    }


def selection_context(summary, task, *, allow_unlabeled=True):
    """Retain compatible rollout series so a review can compare non-adjacent revisions."""
    timeline = summary["timeline"]
    commits = {e["sha"]: e for e in timeline if e["kind"] == "commit"}
    commit_order = {sha: i for i, sha in enumerate(commits)}
    groups = defaultdict(dict)
    anchors = {}
    current = trigger = None
    task_labels = {task, PurePosixPath(task).name}
    for i, entry in enumerate(timeline):
        if entry["kind"] == "commit":
            current = entry["sha"]
            continue
        if re.search(r"(?m)^\s*/run\b", entry["excerpt"]):
            trigger = current
        if not entry["runs"]:
            continue
        if reported := entry.get("reported_sha"):
            matches = [sha for sha in commits if sha.startswith(reported)]
            sha = matches[0] if len(matches) == 1 else None
            basis = "reported PR head"
        else:
            sha = trigger or current
            basis = "inferred from /run" if trigger else "inferred from nearby commit"
        trigger = None
        if not sha:
            continue
        for run in entry["runs"]:
            if run["kind"] != "regular" or not run["valid"]:
                continue
            label = run["task"]
            if label not in task_labels and (label or not allow_unlabeled):
                continue
            key = (run["model"], run["agent"], tuple(run["settings"]))
            batches = groups[key]
            event_id = entry["id"]
            batches[event_id] = [run["passed"], run["valid"], run["unresolved"]]
            anchors[event_id] = (i, sha, basis)

    series = [
        {"model": model, "agent": agent, "settings": settings, "batches": batches}
        for (model, agent, settings), batches in groups.items()
        if any(
            commit_order[anchors[before][1]] < commit_order[anchors[after][1]]
            for before, after in zip(batches, list(batches)[1:])
        )
    ]
    eligible = {key for group in series for key in group["batches"]}
    ranks = {anchors[key][0] for key in eligible}
    author = summary.get("author")
    notes = set()
    selected = {}
    if ranks:
        earliest, latest = min(ranks), max(ranks)
        links = tuple(
            ref
            for key in eligible
            for ref in (f"#issuecomment-{key.split(':')[-1]}", anchors[key][1][:7])
        )
        for i, entry in enumerate(timeline):
            if entry["kind"] == "commit" or entry["runs"] or not entry["excerpt"]:
                continue
            actor, text = entry["actor"], entry["excerpt"]
            if not actor or actor.endswith("[bot]") or text.startswith("/"):
                continue
            if (
                entry.get("path")
                and task.startswith(("tasks/", "lite/", "archive/"))
                and not entry["path"].startswith(task + "/")
            ):
                continue
            if earliest <= i <= latest or any(ref in text for ref in links):
                notes.add(i)
    for event_id in eligible:
        i, sha, basis = anchors[event_id]
        selected[i] = {
            "id": event_id,
            "kind": "rollout",
            "sha": sha,
            "version_basis": basis,
            "revision_index": commit_order[sha],
            "commit_message": commits[sha]["message"][:180],
        }
        for indexes in (range(i - 1, -1, -1), range(i + 1, len(timeline))):
            rank = 0
            for j in indexes:
                note = timeline[j]
                if note["kind"] == "commit" or note["runs"] or not note["excerpt"]:
                    continue
                if (note["actor"] or "").endswith("[bot]") or note[
                    "excerpt"
                ].startswith("/"):
                    continue
                if (
                    note.get("path")
                    and not note["path"].startswith(task + "/")
                    and task.startswith(("tasks/", "lite/", "archive/"))
                ):
                    continue
                notes.add(j)
                rank += 1
                if rank == 2:
                    break

    for j in sorted(notes):
        note = timeline[j]
        is_author = bool(author and note["actor"] == author)
        row = {
            **{key: note[key] for key in ("id", "kind", "actor")},
            "role": "author" if is_author else "review or discussion",
            "excerpt": note["excerpt"],
        }
        if note.get("sha"):
            row["sha"] = note["sha"]
        selected[j] = row
    return {
        "title": summary["title"],
        "focus_task": task,
        "comparable_rollouts": series,
        "timeline": [selected[j] for j in sorted(selected)],
    }


def selection_batches(context, budget=SELECTION_BUDGET):
    """Segment discussion chronologically while keeping compatible endpoints available."""
    if len(json.dumps(context, ensure_ascii=False)) <= budget:
        yield context
        return
    # A long review history needs a shared overview. Only selection uses previews.
    # The reader later gets every in-window human message in full.
    timeline = context["timeline"]
    if sum(row["kind"] != "rollout" for row in timeline) >= 10:
        for limit in (1200, 650, 350, 200):
            overview = []
            for row in timeline:
                text = row.get("excerpt", "")
                if len(text) > limit:
                    tail = limit // 3
                    row = {
                        **row,
                        "excerpt": text[: limit - tail] + " […] " + text[-tail:],
                    }
                overview.append(row)
            preview = {**context, "timeline": overview}
            if len(json.dumps(preview, ensure_ascii=False)) <= budget:
                yield preview
                return
        # Keep more of each note when the timeline itself has to be split.
        timeline = [
            {**row, "excerpt": row["excerpt"][:480] + " […] " + row["excerpt"][-200:]}
            if len(row.get("excerpt", "")) > 680
            else row
            for row in timeline
        ]
    positions = {row["id"]: i for i, row in enumerate(timeline)}
    anchors = [row for row in timeline if row["kind"] == "rollout"]
    base = {**context, "timeline": anchors}
    room = budget - len(json.dumps(base, ensure_ascii=False))
    if room < 2000 and len(anchors) > 2:
        # Keep a boundary revision in both blocks so chronological comparisons can span them.
        middle = len(anchors) // 2
        cut = positions[anchors[middle]["id"]]
        for lo, hi in ((0, cut + 1), (cut, len(timeline))):
            segment = timeline[lo:hi]
            ids = {row["id"] for row in segment if row["kind"] == "rollout"}
            groups = []
            for group in context["comparable_rollouts"]:
                batches = {
                    k: count for k, count in group["batches"].items() if k in ids
                }
                if len(batches) >= 2:
                    groups.append({**group, "batches": batches})
            if groups:
                yield from selection_batches(
                    {**context, "comparable_rollouts": groups, "timeline": segment},
                    budget,
                )
        return
    if room < 2000:
        raise ValueError("Rollout metadata exceeds the selection request budget")

    notes, used = [], 0
    for row in timeline:
        if row["kind"] == "rollout":
            continue
        # JSON escaping can grow a quoted excerpt, so leave room for its envelope.
        for part in text_parts(row["excerpt"], room // 3):
            note = {**row, "excerpt": part}
            size = len(json.dumps(note, ensure_ascii=False)) + 2
            if notes and (
                used + size > room or row["id"] in {item["id"] for item in notes}
            ):
                yield {
                    **base,
                    "timeline": sorted(
                        anchors + notes, key=lambda item: positions[item["id"]]
                    ),
                }
                notes, used = [], 0
            notes.append(note)
            used += size
    if notes or not timeline:
        yield {
            **base,
            "timeline": sorted(anchors + notes, key=lambda item: positions[item["id"]]),
        }


def selected_windows(context, response):
    timeline = {e["id"]: e for e in context["timeline"]}
    order = {key: i for i, key in enumerate(timeline)}
    for window in response["windows"]:
        before = window["before_event_id"]
        after = window["after_event_id"]
        comparable = [
            g["batches"]
            for g in context["comparable_rollouts"]
            if {before, after} <= g["batches"].keys()
        ]
        if not comparable:
            raise ValueError("Selected rollout endpoints are not comparable")
        a, b = timeline[before], timeline[after]
        if order[before] >= order[after] or a["revision_index"] >= b["revision_index"]:
            raise ValueError(
                "Selected rollout endpoints require ordered, distinct revisions"
            )
        kind = window.get("change_kind", "added_inference")
        if kind not in {"added_inference", "restored_requirement"}:
            continue
        if all(
            batch[after][0] * batch[before][1] > batch[before][0] * batch[after][1]
            for batch in comparable
        ):
            continue
        roles = {
            key: window.get(key, [])
            for key in ("before_comment_ids", "decision_comment_ids", "audit_ids")
        }
        notes = {key for ids in roles.values() for key in ids}
        if (
            not notes
            or not notes <= timeline.keys()
            or any(timeline[key]["kind"] == "rollout" for key in notes)
        ):
            raise ValueError(
                "Selected window must cite human discussion from the provided timeline"
            )
        bounds = sorted(notes | {before, after}, key=order.__getitem__)
        yield {
            **roles,
            "first_event_id": bounds[0],
            "last_event_id": bounds[-1],
            "before_run_ids": [before],
            "after_run_ids": [after],
            "before_version": a["sha"],
            "after_version": b["sha"],
            "version_basis": {
                "before": a["version_basis"],
                "after": b["version_basis"],
            },
            "change_kind": kind,
            "summary": window["summary"],
        }
