"""Build the public TB-Science index only after the catalog and outputs agree."""

from .files import DEFAULT_REPO, read, write
from .pr_summary import METADATA_ONLY_TASKS, output_folder
from .tasks import catalog_path, record_path

GENERAL = "general-hardening"
STATS = "statistical-inference"


def build_index(root):
    catalog = read(catalog_path(root, DEFAULT_REPO))
    prs = {p["number"]: p for p in catalog["merged_pull_requests"]}
    if (
        catalog["repository"] != DEFAULT_REPO
        or not prs
        or len(prs) != len(catalog["merged_pull_requests"])
    ):
        raise ValueError("Expected a nonempty, unique TB-Science catalog")
    output = root / "outputs"
    files = set()
    expected = {n: set() for n in prs}
    extra = {n: set() for n in prs}
    for task in catalog["tasks"]:
        for item in task["pull_requests"]:
            if item["task_path"].split("/")[-1] in METADATA_ONLY_TASKS:
                continue
            n = item["number"]
            record = read(record_path(root, DEFAULT_REPO, task, n))
            if record["status"] not in {"finished", "exclude", "no_windows"}:
                raise ValueError(f"PR {n}: {record['status']} for {task['task_id']}")
            if wid := record.get("supplement", {}).get("window_id"):
                extra[n].add(wid)
            expected[n].update(w["snapshot"] for w in record["windows"])

    def check(mode, number):
        folder = f"pr-{number}"
        path = output / "log" / mode / folder / "evidence.json"
        log = read(path)
        files.add(path)
        if (log["repo"], log["pr_number"], log["mode"]) != (DEFAULT_REPO, number, mode):
            raise ValueError(f"Wrong provenance in {path}")
        windows = {w["window_id"]: w for w in log["windows"]}
        designs = {
            wid
            for wid, w in windows.items()
            if w.get("spec", {}).get("change_kind") == "supplement"
        }
        if designs != (extra[number] if mode == STATS else set()):
            raise ValueError(f"Supplement mismatch in {path}")
        if {
            w["snapshot"] for wid, w in windows.items() if wid not in designs
        } != expected[number]:
            raise ValueError(f"Window mismatch in {path}")
        for w in windows.values():
            for alias in w.get("merged_into", []):
                target = output / STATS / alias["canonical_file"]
                if (
                    "## " + alias["canonical_title"]
                    not in target.read_text().splitlines()
                    or not set(alias["sources"]) <= w["sources"].keys()
                ):
                    raise ValueError(f"Broken merged skill in {path}")
            if mode == STATS and w["status"] not in {"cards", "skip"}:
                raise ValueError(f"Incomplete window in {path}")
        for skill in log["skills"]:
            directory = output_folder(skill["kind"]) if mode == GENERAL else mode
            file = output / directory / folder / skill["file"]
            files.add(file)
            lines = file.read_text().splitlines()
            if mode == GENERAL:
                sources = log["evidence"]
                title = "# " + skill["title"]
            else:
                sources = windows[skill["window_id"]]["sources"]
                start, end = skill["lines"]
                if not 1 <= start < end <= len(lines):
                    raise ValueError(f"Invalid range in {file}")
                lines = lines[start - 1 : end]
                title = "## " + skill["title"]
            if (
                not lines
                or lines[0] != title
                or not skill["sources"]
                or not set(skill["sources"]) <= sources.keys()
            ):
                raise ValueError(f"Broken skill or citation in {file}")
        return log["skills"]

    groups = {"skill": [], "summary": []}
    collection = []
    for n, pr in sorted(prs.items()):
        url = f"https://github.com/{DEFAULT_REPO}/pull/{n}"
        if not pr["merged_at"] or pr["url"] != url:
            raise ValueError(f"Invalid merged PR {n}")
        (entry,) = check(GENERAL, n)
        title = entry["title"].replace("|", "／").replace("[", "［").replace("]", "］")
        general = f"[{title}]({output_folder(entry['kind'])}/pr-{n}/{entry['file']})"
        evidence = f"[通用](log/{GENERAL}/pr-{n}/evidence.json)"
        review = f"pr/reviews/pr-{n}.json"
        if (root / review).is_file():
            evidence += f" · [时间线](../{review})"
        stats = "—"
        if expected[n] or extra[n]:
            cards = check(STATS, n)
            for card in cards:
                label = {
                    "design": "原题设计",
                    "revision": "修订",
                    "paired": "评测对比",
                }[card.get("kind", "paired")]
                topic = card["file"][:-3]
                action = (
                    card["title"]
                    .replace("|", "／")
                    .replace("[", "［")
                    .replace("]", "］")
                )
                collection.append(
                    f"| {topic} | [{action}](pr-{n}/{card['file']}) | {label} | [#{n}](../log/{STATS}/pr-{n}/evidence.json) |"
                )
            stats = f"[{len(cards)} 条]({STATS}/pr-{n}/)" if cards else "0 条"
            evidence += f" · [统计](log/{STATS}/pr-{n}/evidence.json)"
        groups[entry["kind"]].append(
            f"| [#{n}]({url}) | {general} | {stats} | {evidence} |"
        )

    actual = set(output.glob("log/*/pr-*/evidence.json")) | set(
        output.glob("*/pr-*/*.md")
    )
    if files != actual:
        raise ValueError(f"Unindexed or missing outputs: {sorted(files ^ actual)[:5]}")
    latest = max(p["merged_at"] for p in prs.values())
    lines = [
        "# TB-Science 技能索引",
        "",
        f"本批覆盖 {len(prs)} 个已合并 PR，最近一次合并时间为 {latest}。通用模式产出 {len(groups['skill'])} 份技能和 {len(groups['summary'])} 份摘要。统计模式共收录 {len(collection)} 条方法，涵盖评测对比、原题设计和修订。",
        "",
        "PR 编号链接到原始讨论。统计技能按动作计数，同一文件可以包含多个动作。[按统计概念浏览](statistical-inference/README.md)。横线表示没有发布统计窗口。时间线包含讨论、提交和已归档窗口的代码差异。`pr/_evidence/` 指向完整归档中的原始记录",
        "",
    ]
    for key, heading in (
        ("skill", "通用加难技能"),
        ("summary", "维护及证据有限的摘要"),
    ):
        lines.extend(
            [
                f"## {heading}",
                "",
                "| PR | 主题 | 统计技能 | 证据 |",
                "| --- | --- | --- | --- |",
                *groups[key],
                "",
            ]
        )
    write(
        output / STATS / "README.md",
        "\n".join(
            [
                "# 统计与机器学习加难方法",
                "",
                "按统计主题排列。原题设计来自单个版本，修订依据已落地的改法。评测对比记录两端试跑，单项动作的效果仍需独立验证。",
                "",
                "| 主题 | 改题动作 | 证据类型 | 来源 |",
                "| --- | --- | --- | --- |",
                *sorted(collection),
                "",
            ]
        ),
    )
    write(output / "README.md", "\n".join(lines))
    return lines[2]
