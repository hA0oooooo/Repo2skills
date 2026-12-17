"""Incremental statistical extraction from one merged task state or revision."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .endpoint import CONTEXT_BUDGET, evidence_parts, pr_entries
from .extract import validate_cards
from .files import DEFAULT_REPO, digest, dump, evidence_path, read, save
from .github import flat, require_merged
from .llm import Model
from .pr_summary import METADATA_ONLY_PRS, METADATA_ONLY_TASKS
from .publish import publish, source_locations
from .skill_evidence import SOURCE_CHARS, render_evidence
from .tasks import catalog_path, record_path

MODE = "statistical-inference"


def material(inv, task, cited):
    files = flat(inv["pages"]["files"])
    entries = []
    primary = set()
    for key, label, text in pr_entries(inv)[1:]:
        if key.startswith("diff:"):
            if not label.startswith(task + "/"):
                continue
            file = files[int(key.split(":")[-1]) - 1]
            if file["status"] == "removed":
                continue
            if file["status"] == "added":
                text = "\n".join(
                    line[1:] for line in text.splitlines() if line.startswith("+")
                )
                key = key.replace("diff:pr:", "file:")
            primary.add(key)
        elif key == "pr:body" or inv["pr"]["user"]["login"] in label:
            primary.add(key)
        entries.append((key, label, text))
    refs = {}
    for _, group in evidence_parts(entries, CONTEXT_BUDGET, item_budget=SOURCE_CHARS):
        refs.update(group)

    def rank(key):
        path = Path(refs[key][0]["label"])
        if path.name == "instruction.md":
            return 0
        if key in cited or key.replace("file:", "diff:pr:") in cited:
            return 1
        if key == "pr:body" or path.name == "README.md":
            return 2
        if key.startswith(("comments:", "reviews:", "inline:")):
            return 3
        return 4

    kept = {}
    size = 0
    for key in sorted(refs, key=rank):
        span = refs[key][0]
        cost = len(span["text"]) + len(span["label"]) + len(key) + 12
        if size + cost <= CONTEXT_BUDGET:
            kept[key] = refs[key]
            size += cost
    return kept, {k for k in kept if k.partition("@")[0] in primary}


def process(root, task, item, model, prompt, titles):
    n = item["number"]
    repo = DEFAULT_REPO
    path = record_path(root, repo, task, n)
    record = read(path)
    folder = f"pr-{n}"
    log_path = root / "outputs/log" / MODE / folder / "evidence.json"
    log = read(log_path) if log_path.exists() else {"skills": []}
    prior = record.get("supplement", {})
    wid = prior.get("window_id")
    inv = read(evidence_path(root, repo, n) / "inventory.json")
    require_merged(inv["pr"])
    general = read(root / f"outputs/log/general-hardening/pr-{n}/evidence.json")
    refs, primary = material(inv, item["task_path"], general["evidence"])
    context, _ = render_evidence(refs, refs)
    key = digest(
        dump(
            [
                prompt,
                model.model,
                model.effort,
                context,
                sorted(primary),
                item["task_path"],
            ]
        ).encode()
    )
    saved = [s for s in log["skills"] if s["window_id"] == wid]
    if prior.get("key") == key:
        if prior["status"] == "skip":
            return
        if saved and all(
            (root / "outputs" / MODE / folder / s["file"]).is_file() for s in saved
        ):
            return
    existing = titles.difference(s["title"] for s in saved)
    result = (
        model.structured(
            prompt,
            {
                "task": item["task_path"],
                "title": item["title"],
                "context": context,
                "primary_ids": sorted(primary),
                "existing_titles": sorted(existing),
            },
        )
        if primary
        else {"cards": [], "reason": "缺少题目或作者材料"}
    )
    cards = result["cards"]
    if not isinstance(cards, list):
        raise TypeError("Expected cards array")
    cards = [c for c in cards if c["title"].strip() not in existing]
    validate_cards(cards, refs.keys(), primary)
    if any(c["kind"] not in {"design", "revision"} for c in cards):
        raise ValueError("Unknown evidence type")
    state = {"key": key, "status": "cards" if cards else "skip"}
    if cards or wid:
        spec = {
            "repo": repo,
            "pr_number": n,
            "task_id": item["task_path"],
            "version": inv["pr"]["head"]["sha"],
            "url": item["url"],
            "change_kind": "supplement",
        }
        wid = digest(dump([repo, n, task["task_id"], "supplement"]).encode())[:20]
        cited = {k for c in cards for k in c["sources"]}
        window = {
            "window_id": wid,
            "snapshot_schema": 4,
            "spec": spec,
            "status": state["status"],
            "sources": {k: source_locations(refs[k]) for k in sorted(cited)},
        }
        publish(root, {"window": spec, "window_id": wid}, MODE, window, cards)
        state["window_id"] = wid
    if not cards:
        state["reason"] = result.get("reason", "")
    record["supplement"] = state
    save(path, record)
    titles.update(c["title"].strip() for c in cards)
    print(f"PR {n}: +{len(cards)}", flush=True)


def supplement(root, workers=1):
    catalog = read(catalog_path(root, DEFAULT_REPO))
    prompt = (root / "prompts" / MODE / "design.md").read_text()
    titles = {
        s["title"]
        for p in (root / "outputs/log" / MODE).glob("pr-*/evidence.json")
        for s in read(p)["skills"]
    }

    def run(task):
        model = Model(root)
        failures = []
        for item in task["pull_requests"]:
            n = item["number"]
            if (
                Path(item["task_path"]).name in METADATA_ONLY_TASKS
                or (DEFAULT_REPO, n) in METADATA_ONLY_PRS
            ):
                continue
            try:
                process(root, task, item, model, prompt, titles)
            except (ValueError, RuntimeError, KeyError, OSError, TypeError) as e:
                failures.append(n)
                print(f"PR {n} failed: {e}", flush=True)
        return failures

    with ThreadPoolExecutor(max_workers=workers) as pool:
        failed = [n for batch in pool.map(run, catalog["tasks"]) for n in batch]
    if failed:
        raise RuntimeError(f"Retry supplement for {failed}")
