import re
from datetime import UTC, datetime
from uuid import uuid4

from .endpoint import endpoint_parts
from .files import digest, dump, evidence_path, read, save, window_id
from .llm import usage_summary
from .publish import publish, window_record
from .skill_evidence import SOURCE_CHARS, skill_prompts, writing_input

SKILL_FORMAT = 9
SOURCE_MARKERS = re.compile(
    r"(?im)github\.com/|\b(?:comments|reviews|inline|diff):[\w:.-]+|"
    r"\bPR\s*#\s*\d+|^#{2,6}\s*(?:来源|出处|证据引用|实测结果|rollout)"
)

MODES = ("general-hardening", "statistical-inference")


def verify(snapshot):
    m = read(snapshot / "manifest.json")
    w = m["window"]
    expected = window_id(m["repo_id"], w, schema_version=m["schema_version"])
    if m["window_id"] != expected:
        raise ValueError("Window identity mismatch")
    if m["snapshot_id"] != digest(dump([m["files"], w]).encode())[:20]:
        raise ValueError("Snapshot identity mismatch")
    referenced = {"events.jsonl", "runs.jsonl", "commits.jsonl", "diffs/net.patch"}
    referenced.update(a["file"] for a in m.get("assets", []) if "file" in a)
    if not referenced <= m["files"].keys():
        raise ValueError("Manifest references data outside its inventory")
    for name, expected in m["files"].items():
        file = (snapshot / name).resolve()
        if (
            not file.is_relative_to(snapshot.resolve())
            or digest(file.read_bytes()) != expected
        ):
            raise ValueError(f"Invalid snapshot file: {name}")
    return m


def validate_cards(cards, allowed, primary=None):
    if primary is None:
        primary = {k for k in allowed if k.startswith("diff:")}
    if len({card["title"].strip() for card in cards}) != len(cards):
        raise ValueError("Duplicate skill titles in a window")
    for card in cards:
        if (
            not card["title"].strip()
            or "\n" in card["title"]
            or not card["topic"].strip()
            or not card["markdown"].strip()
            or not card["sources"]
            or not set(card["sources"]) <= allowed
            or not primary.intersection(card["sources"])
        ):
            raise ValueError("Missing card text or invalid evidence IDs")
        if SOURCE_MARKERS.search(card["title"] + "\n" + card["markdown"]):
            raise ValueError("Skill body contains a source reference")


def extraction_key(snapshot_id, model, budget, prompts):
    return digest(
        dump(
            [SKILL_FORMAT, snapshot_id, model.model, model.effort, budget, prompts]
        ).encode()
    )


def extract(root, snapshot, mode, model, budget, context_only=False, cache=None):
    snapshot = snapshot.absolute()
    m = verify(snapshot)
    if mode == "general-hardening":
        from .pr_summary import pr_snapshots, summarize

        spec = m["window"]
        repo, number = spec["repo"], spec["pr_number"]
        inventory = read(evidence_path(root, repo, number) / "inventory.json")
        return summarize(
            root,
            inventory,
            pr_snapshots(root, inventory) | {snapshot},
            model,
            budget,
            context_only,
            cache,
        )
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    base = evidence_path(root, m["window"]["repo"], m["window"]["pr_number"])
    dest = base / "extractions" / m["window_id"] / m["snapshot_id"] / mode / stamp
    prompts = skill_prompts(root, mode)
    run = {
        "skill_format": SKILL_FORMAT,
        "window_id": m["window_id"],
        "snapshot_id": m["snapshot_id"],
        "mode": mode,
        "model": model.model if model else None,
        "effort": model.effort if model else None,
        "budget": budget,
        "input_key": extraction_key(m["snapshot_id"], model, budget, prompts)
        if model
        else None,
    }
    start = len(model.calls) if model else 0
    try:
        parts = endpoint_parts(snapshot, m, budget, item_budget=SOURCE_CHARS)
        run.update(
            status="context_ready", input_chars=[len(context) for context, _ in parts]
        )
        if not context_only:
            payload, excerpts = writing_input(parts, model, prompts, budget, run, cache)
            if run.get("lost_diff"):
                result = {
                    "status": "needs_evidence",
                    "reason": "No selected net diff fit the writing context",
                }
            else:
                result = model.structured(prompts["writer"], payload)
            if result.get("status") == "skip" and run["omitted_groups"]:
                result = {
                    "status": "needs_evidence",
                    "reason": "Budget omitted potentially relevant actions",
                }
            status = result["status"]
            if (
                status == "cards"
                and isinstance(result.get("cards"), list)
                and result["cards"]
            ):
                validate_cards(result["cards"], excerpts.keys())
                run["method_count"] = len(result["cards"])
            elif (
                status in {"skip", "needs_evidence"}
                and str(result.get("reason", "")).strip()
            ):
                run["reason"] = result["reason"]
                result = {"status": status, "reason": result["reason"]}
            else:
                raise ValueError("Unrecognized extraction result")
            if status in {"cards", "skip"}:
                record = window_record(root, snapshot, m, dest, result, excerpts)
                run["cards"] = publish(root, m, mode, record, result.get("cards", []))
            run["status"] = status
        save(
            dest / "run.json",
            {
                **run,
                "usage": usage_summary(model.calls[start:])
                if model
                else usage_summary([]),
            },
        )
    except Exception as exc:
        save(
            dest / "run.json",
            {
                **run,
                "status": "failed",
                "error": str(exc),
                "usage": usage_summary(model.calls[start:])
                if model
                else usage_summary([]),
            },
        )
        raise
    return dest
