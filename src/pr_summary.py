"""Write one general design summary for a merged PR."""

import fcntl
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .endpoint import (
    CONTEXT_BUDGET,
    endpoint_parts,
    evidence_parts,
    pack,
    pr_entries,
)
from .extract import SOURCE_MARKERS, verify
from .files import digest, dump, evidence_path, pr_path, read, rows, save, write
from .github import require_merged, task_paths
from .llm import usage_summary
from .publish import filename, source_locations
from .skill_evidence import SOURCE_CHARS, local_id, skill_prompts, writing_input
from .tasks import manual_records, record_path

MODE = "general-hardening"
SUMMARIES = "summaries"
METADATA_ONLY_PRS = {("harbor-framework/terminal-bench-science", 1537)}
METADATA_ONLY_TASKS = {
    "aminoglycoside-gene-mining",
    "betalactam-multimodal-transfer",
    "protein-active-learning",
}


def output_folder(kind):
    return {"skill": MODE, "summary": SUMMARIES}[kind]


def pr_snapshots(root, repo, number):
    paths = set()
    inventory = read(evidence_path(root, repo, number) / "inventory.json")
    for task, _ in manual_records(root, repo, inventory, task_paths(inventory)):
        path = record_path(root, repo, task, number)
        if path.exists():
            for w in read(path)["windows"]:
                if (
                    w.get("snapshot")
                    and (root / w["snapshot"] / "manifest.json").exists()
                ):
                    paths.add(root / w["snapshot"])
    return paths


def summarize(
    root,
    inventory,
    snapshots,
    model,
    budget=CONTEXT_BUDGET,
    context_only=False,
    cache=None,
):
    pr = inventory["pr"]
    require_merged(pr)
    repo = inventory["repo"]
    number = pr["number"]
    paths = task_paths(inventory)
    restricted = (repo, number) in METADATA_ONLY_PRS or any(
        Path(path).name in METADATA_ONLY_TASKS for path in paths
    )

    def start(snapshot):
        m = read(snapshot / "manifest.json")
        target = m["window"]["first_event_id"]
        return next(
            (
                event["time"]
                for event in rows(snapshot / "events.jsonl")
                if event["id"] == target
            ),
            "",
        )

    snapshots = (
        []
        if restricted
        else sorted(
            {path.absolute() for path in snapshots},
            key=lambda path: (start(path), path),
        )
    )
    entries = pr_entries(
        inventory, metadata_only=restricted, endpoints_only=bool(snapshots)
    )
    parts = (
        [pack(entries, min(budget, 3500))]
        if snapshots
        else list(
            evidence_parts(entries[1:], budget, entries[:1], item_budget=SOURCE_CHARS)
        )
    )
    windows = []
    aliases = {}
    for number_in_pr, snapshot in enumerate(snapshots, 1):
        manifest = verify(snapshot)
        if (manifest["window"]["repo"], manifest["window"]["pr_number"]) != (
            repo,
            number,
        ):
            raise ValueError("PR summary contains a snapshot from a different PR")
        wid = manifest["window_id"]
        namespace = f"w{number_in_pr}"
        for text, refs in endpoint_parts(
            snapshot, manifest, budget, item_budget=SOURCE_CHARS
        ):
            parts.append(
                (text, {f"{namespace}/{key}": spans for key, spans in refs.items()})
            )
            aliases.update({f"{namespace}/{key}": f"{wid}/{key}" for key in refs})
        windows.append(
            {
                "window_id": wid,
                "snapshot": snapshot.relative_to(root).as_posix(),
                "net_patch": (snapshot / "diffs/net.patch")
                .relative_to(root)
                .as_posix(),
                "rollout": manifest["endpoint_results"],
            }
        )
    prompts = skill_prompts(root, MODE)
    if restricted:
        prompts["writer"] += (
            "\n仅根据 PR 标题写简洁的非操作性归档摘要。kind 必须为 summary。"
        )
    key = digest(
        dump(
            [
                model.model if model else None,
                model.effort if model else None,
                [context for context, _ in parts],
                windows,
                prompts,
                budget,
            ]
        ).encode()
    )
    source = evidence_path(root, repo, number)

    def output(kind):
        return pr_path(root / "outputs" / output_folder(kind), repo, number)

    log_path = pr_path(root / "outputs/log" / MODE, repo, number) / "evidence.json"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    dest = source / "extractions" / "pr-summary" / stamp
    receipt = {
        "mode": MODE,
        "scope": "pr",
        "model": model.model if model else None,
        "effort": model.effort if model else None,
        "input_chars": [len(context) for context, _ in parts],
        "windows": windows,
        "status": "context_ready",
    }
    source.mkdir(parents=True, exist_ok=True)
    with (source / "pr-summary.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = read(log_path) if log_path.exists() else {}
        previous_files = {
            output(entry["kind"]) / entry["file"]
            for entry in previous.get("skills", [])
        }
        if previous and not context_only:
            for entry in previous["skills"]:
                if entry["kind"] != "summary":
                    continue
                old = output("skill") / entry["file"]
                new = output("summary") / entry["file"]
                if old.is_file() and not new.exists():
                    new.parent.mkdir(parents=True, exist_ok=True)
                    old.rename(new)
            run_path = root / previous["run"]
            if run_path.is_file() and all(file.is_file() for file in previous_files):
                run = read(run_path)
                cards = sorted(
                    file.relative_to(root).as_posix() for file in previous_files
                )
                if run.get("cards") != cards:
                    save(run_path, {**run, "cards": cards})
        if (
            previous.get("input_key") == key
            and all(file.is_file() for file in previous_files)
            and (root / previous["run"]).is_file()
            and not context_only
        ):
            return (root / previous["run"]).parent
        if context_only:
            save(dest / "run.json", receipt)
            return dest

        start = len(model.calls)
        try:
            if not snapshots and len(parts) == 1:
                context, used = parts[0]
                payload = {"context": context, "allowed_source_ids": sorted(used)}
                receipt.update(
                    evidence_requests=0,
                    writing_chars=[len(context)],
                    writing_sources=len(used),
                    omitted_groups=0,
                )
            else:
                payload, used = writing_input(
                    parts, model, prompts, budget, receipt, cache
                )
            result = model.structured(prompts["writer"], payload)
            title = result["title"].strip()
            body = result["markdown"].strip()
            sources = result["sources"]
            kind = result["kind"]
            if (
                kind not in {"skill", "summary"}
                or (restricted and kind != "summary")
                or (
                    kind == "skill"
                    and not any(local_id(k).startswith("diff:") for k in sources)
                )
                or not title
                or "\n" in title
                or not body
                or not sources
                or not set(sources) <= used.keys()
                or SOURCE_MARKERS.search(title + "\n" + body)
            ):
                raise ValueError("Invalid PR summary or evidence IDs")
            name = (
                filename(Path(paths[0]).name) if len(paths) == 1 else f"pr-{number}.md"
            )
            sources = [aliases.get(ref, ref) for ref in sources]
            used = {aliases.get(ref, ref): spans for ref, spans in used.items()}
            file = output(kind) / name
            write(file, f"# {title}\n\n{body}\n")
            log = {
                "repo": repo,
                "pr_number": number,
                "mode": MODE,
                "scope": "pr",
                "run": (dest / "run.json").relative_to(root).as_posix(),
                "input_key": key,
                "windows": windows,
                "skills": [
                    {"file": name, "title": title, "kind": kind, "sources": sources}
                ],
                "evidence": {ref: source_locations(used[ref]) for ref in sources},
            }
            for old in previous_files - {file}:
                old.unlink(missing_ok=True)
            receipt.update(
                status="cards",
                method_count=1,
                kind=kind,
                cards=[
                    file.relative_to(root).as_posix(),
                ],
            )
            save(
                dest / "run.json",
                {**receipt, "usage": usage_summary(model.calls[start:])},
            )
            save(log_path, log)
        except Exception as error:
            save(
                dest / "run.json",
                {
                    **receipt,
                    "status": "failed",
                    "error": str(error),
                    "usage": usage_summary(model.calls[start:]),
                },
            )
            raise
    return dest
