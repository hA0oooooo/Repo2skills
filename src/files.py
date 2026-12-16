import hashlib
import json
import os
import re
import tempfile
from pathlib import Path


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2)


def write(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(content.encode() if isinstance(content, str) else content)
    os.replace(tmp.name, path)


def save(path, obj):
    write(path, dump(obj) + "\n")


def lines(path, rows):
    write(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def read(path):
    return json.loads(Path(path).read_text())


def rows(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()]


def digest(data):
    return hashlib.sha256(data).hexdigest()


DEFAULT_REPO = "harbor-framework/terminal-bench-science"


def repository(value):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", value, re.ASCII) or any(
        p in {".", ".."} or p.startswith("-") for p in value.split("/")
    ):
        raise ValueError("Expected OWNER/REPO")
    return value


def repo_path(base, repo):
    repo = repository(repo).lower()
    return base if repo == DEFAULT_REPO else base / "repos" / repo


def pr_path(base, repo, number):
    if not str(number).isascii() or not str(number).isdigit() or int(number) < 1:
        raise ValueError("Expected a positive PR number")
    return repo_path(base, repo) / f"pr-{int(number)}"


def evidence_path(root, repo, number):
    return pr_path(root / "data/_evidence", repo, number)


def window_id(repo_id, spec, *, schema_version):
    identity = [
        repo_id,
        spec["pr_number"],
        spec["first_event_id"],
        spec["last_event_id"],
        spec["before_version"],
        spec["after_version"],
    ]
    if schema_version >= 2:
        identity.append(spec.get("task_id"))
    return digest(dump(identity).encode())[:20]
