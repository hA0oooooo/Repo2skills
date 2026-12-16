"""Select evidence by ID, then rebuild the writing context from original source text."""

import json

SOURCE_CHARS = 1800
COMMON = {"pr", "pr:body", "window", "results", "assets"}


def local_id(key):
    return key.rsplit("/", 1)[-1]


def read_evidence(parts, model, prompt, cache=None):
    sources = {key: span for _, refs in parts for key, span in refs.items()}
    selected = {}
    for context, refs in parts:
        choices = [key for key in refs if local_id(key) not in COMMON]
        if not choices:
            continue
        # A PR summary adds a window namespace only after reading the same original block.
        by_id = {local_id(key): key for key in choices}
        if cache is not None and context in cache:
            selected.update({by_id[k]: v for k, v in cache[context].items()})
            continue
        result = model.structured(
            prompt, {"context": context, "selectable_source_ids": list(by_id)}
        )
        picked = {}
        for item in result["evidence"]:
            key = item["id"]
            if key not in by_id:
                raise ValueError(f"Unknown evidence ID from the reader: {key}")
            detail = item["detail"].strip()
            picked.setdefault(key, detail[:180])
        selected.update({by_id[k]: v for k, v in picked.items()})
        if cache is not None:
            cache[context] = picked

    return sources, selected


def render_evidence(sources, keys):
    refs = {key: spans for key, spans in sources.items() if key in keys}
    sections = []
    for key, spans in refs.items():
        for span in spans:
            sections.append(f"## [{key}] {span['label']}\n{span['text']}")
    return "\n\n".join(sections), refs


def select_evidence(
    parts, model, reader, prioritizer, budget, mode, receipt, cache=None
):
    """Spend the common writing budget on complete actions before supporting details."""
    sources, selected = read_evidence(parts, model, reader, cache)
    fixed = {key for key in sources if local_id(key) in COMMON}
    receipt.update(evidence_sources=len(selected), omitted_groups=0)
    complete = render_evidence(sources, fixed | selected.keys())
    if len(complete[0]) <= budget:
        return complete

    fixed_text, _ = render_evidence(sources, fixed)
    if len(fixed_text) >= budget:
        raise ValueError("Version metadata exceeds the writing budget")

    index = [
        {
            "id": key,
            "source": sources[key][0]["label"].split(" b/")[-1][-72:],
            "detail": detail[:120],
            "chars": len(render_evidence(sources, {key})[0]) + 2,
        }
        for key, detail in selected.items()
    ]
    ranked = []
    for batch in evidence_index_batches(index, budget):
        allowed = {item["id"] for item in batch}
        result = model.structured(
            prioritizer,
            {
                "mode": mode,
                "available_chars": budget - len(fixed_text),
                "evidence_index": batch,
            },
        )
        groups = []
        for group in result["groups"]:
            keys = set(group["ids"])
            extra = list(dict.fromkeys(group.get("extra", [])))
            if not keys or not (keys | set(extra)) <= allowed:
                raise ValueError("Invalid source IDs in window evidence priorities")
            groups.append((keys, extra))
        ranked.append(groups)

    kept = set(fixed)
    extras = []
    missing = []
    for priority in range(max(map(len, ranked), default=0)):
        for groups in ranked:
            if priority >= len(groups):
                continue
            core, extra = groups[priority]
            if len(render_evidence(sources, kept | core)[0]) <= budget:
                kept.update(core)
                extras.append(extra)
            else:
                missing.append(core)
    for priority in range(max(map(len, extras), default=0)):
        for extra in extras:
            if priority < len(extra):
                key = extra[priority]
                if len(render_evidence(sources, kept | {key})[0]) <= budget:
                    kept.add(key)
    receipt["omitted_groups"] = sum(not core <= kept for core in missing)
    if any(local_id(key).startswith("diff:") for key in selected) and not any(
        local_id(key).startswith("diff:") for key in kept
    ):
        receipt["lost_diff"] = True
    return render_evidence(sources, kept)


def writing_input(parts, model, prompts, budget, receipt, cache=None):
    start = len(model.calls)
    context, refs = select_evidence(
        parts,
        model,
        prompts["reader"],
        prompts["priority"],
        budget,
        receipt["mode"],
        receipt,
        cache,
    )
    receipt.update(
        writing_sources=sum(local_id(key) not in COMMON for key in refs),
        evidence_requests=len(model.calls) - start,
        writing_chars=[len(context)],
    )
    return {"context": context, "allowed_source_ids": sorted(refs)}, refs


def skill_prompts(root, mode):
    folder = root / "prompts"
    return {
        "writer": (folder / mode / "extract.md").read_text(),
        "reader": (folder / "shared/read-skill-evidence.md").read_text(),
        "priority": (folder / "shared/prioritize-evidence.md").read_text(),
    }


def evidence_index_batches(items, budget):
    batch = []
    size = 0
    for item in items:
        length = len(json.dumps(item, ensure_ascii=False)) + 2
        if batch and size + length > budget:
            yield batch
            batch, size = [], 0
        batch.append(item)
        size += length
    if batch:
        yield batch
