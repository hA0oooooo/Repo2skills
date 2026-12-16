"""Classify candidate tasks and select revision windows from merged PRs."""

from .archive import resolve
from .files import DEFAULT_REPO, evidence_path, read, save
from .github import collect, flat, repository, require_merged, task_paths
from .llm import Model, usage_summary
from .tasks import manual_records, record_pr
from .windows import (
    TIMELINE_FORMAT,
    brief,
    selected_windows,
    selection_batches,
    selection_context,
)


def classify(root, inv, model, paths):
    result = []
    for task in paths:
        source = f"path:{task}"
        row = {"task_id": task, "source_ids": [source]}
        if task.startswith("tasks/life-sciences/"):
            # The umbrella includes disciplines other than biology. Only
            # accept unambiguous paths automatically.
            domain = task.split("/")[2]
            if domain in {
                "biology",
                "medicine",
                "genetics",
                "neuroscience",
                "biochemistry",
                "ecology",
                "microbiology",
            }:
                result.append(
                    {**row, "decision": "include", "reason": "life-sciences/" + domain}
                )
                continue
        if model is None:
            result.append(
                {
                    **row,
                    "decision": "uncertain",
                    "reason": "review title and instruction",
                }
            )
            continue
        evidence = {
            "title": inv["pr"]["title"],
            "task_id": task,
            "sources": {source: task},
        }
        files = flat(inv["pages"]["files"])
        instruction = next(
            (f for f in files if f["filename"] == task + "/instruction.md"), {}
        )
        evidence["sources"]["pr_body"] = (inv["pr"].get("body") or "")[:2200]
        if instruction.get("patch"):
            evidence["sources"]["instruction"] = instruction["patch"][:4000]
        prompt = (root / "prompts/shared/select-biology.md").read_text()
        verdict = model.structured(prompt, evidence)
        if (
            verdict.get("decision") not in {"include", "exclude", "uncertain"}
            or not set(verdict["source_ids"]) <= evidence["sources"].keys()
        ):
            raise ValueError("Invalid task classification")
        result.append({**verdict, "task_id": task})
    return result


def discover(root, args, chosen=None):
    repo = repository(args.repo)
    source = evidence_path(root, repo, args.pr)
    inv = (
        read(source / "inventory.json") if args.cached else collect(root, repo, args.pr)
    )
    require_merged(inv["pr"])
    summary = brief(inv)
    save(
        source / "index.json",
        {
            **summary,
            "timeline": [
                {**entry, "excerpt": entry["excerpt"][:700]}
                if "excerpt" in entry
                else entry
                for entry in summary["timeline"]
            ],
        },
    )
    paths = task_paths(inv)
    pairs = [chosen] if chosen else manual_records(root, repo, inv, paths)
    model = Model(root) if args.select and pairs else None
    for task, item in pairs:
        path, record = record_pr(root, repo, task, item)
        focus = item["task_path"]
        context = (
            selection_context(summary, focus, allow_unlabeled=len(paths) <= 1)
            if args.select
            else None
        )
        comparable = context and context["comparable_rollouts"]
        start = len(model.calls) if model else 0
        verdict = (
            classify(root, inv, model if comparable else None, [focus])[0]
            if repo.lower() == DEFAULT_REPO
            else {"decision": "include", "reason": "PR review history"}
        )
        record["classification"] = verdict
        if model:
            record["classification_usage"] = usage_summary(model.calls[start:])
        if args.select:
            prior_steps = record["windows"]
            record["windows"] = []
            record.update(
                timeline_format=TIMELINE_FORMAT,
                status=verdict["decision"],
                reason=verdict["reason"],
            )
            if not comparable:
                record.update(
                    status="no_windows",
                    reason="缺少同模型、同 agent、同设置的两批有效常规评测",
                    selection_usage=usage_summary([]),
                )
            elif verdict["decision"] == "include":
                prompt = (root / "prompts/shared/select-windows.md").read_text()
                start = len(model.calls)
                parts = list(selection_batches(context))
                candidates = {}
                reasons = []
                event_order = {e["id"]: i for i, e in enumerate(context["timeline"])}
                for part in parts:
                    result = model.structured(prompt, part)
                    if result.get("reason"):
                        reasons.append(result["reason"])
                    for w in selected_windows(part, result):
                        key = (w["before_version"], w["after_version"])
                        if key not in candidates:
                            candidates[key] = w
                            continue
                        previous = candidates[key]
                        first = "first_event_id"
                        last = "last_event_id"
                        previous[first] = min(
                            previous[first], w[first], key=event_order.__getitem__
                        )
                        previous[last] = max(
                            previous[last], w[last], key=event_order.__getitem__
                        )
                        for field in (
                            "before_comment_ids",
                            "decision_comment_ids",
                            "audit_ids",
                        ):
                            previous[field] = sorted(
                                set(previous[field] + w[field]),
                                key=event_order.__getitem__,
                            )
                record.update(
                    status="selected" if candidates else "no_windows",
                    reason=None if candidates else (reasons[0] if reasons else None),
                    selection_usage=usage_summary(model.calls[start:]),
                    selection_parts=len(parts),
                )
                for w in sorted(
                    candidates.values(),
                    key=lambda w: event_order[w["before_run_ids"][0]],
                ):
                    spec = resolve(
                        {**w, "task_id": focus, "repo": repo, "pr_number": args.pr}, inv
                    )
                    reused = next(
                        (step for step in prior_steps if step["spec"] == spec), None
                    )
                    record["windows"].append(reused or {"spec": spec})
        else:
            record.setdefault("status", "discovered")
        save(path, record)
        print(path, flush=True)
