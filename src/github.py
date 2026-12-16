import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from time import sleep

from .files import evidence_path, repository, save


def gh(*args):
    for attempt in range(3):
        result = subprocess.run(["gh", "api", *args], check=False, capture_output=True)
        if not result.returncode:
            return json.loads(result.stdout)
        error = result.stderr.decode(errors="replace")[:400]
        if attempt == 2 or not re.search(r"HTTP (502|503|504)\b", error):
            raise RuntimeError("GitHub API: " + error)
        sleep(2 ** (attempt + 1))


def pages(endpoint):
    join = "&" if "?" in endpoint else "?"
    return gh("--paginate", "--slurp", endpoint + join + "per_page=100")


def flat(batches):
    return [item for batch in batches for item in batch]


def require_merged(pr):
    if pr.get("state") != "closed" or not (
        pr.get("merged_at") or pr.get("merged") is True
    ):
        raise ValueError(f"PR #{pr.get('number', '?')} must be closed and merged")


def catalog(repo, limit):
    endpoint = f"repos/{repo}/pulls?state=closed&sort=created&direction=desc"
    page = 1
    count = 0
    page_size = 100
    while True:
        batch = gh(endpoint + f"&per_page={page_size}&page={page}")
        for item in batch:
            if item["state"] != "closed" or not item["merged_at"]:
                continue
            yield item
            count += 1
            if limit and count >= limit:
                return
        if len(batch) < page_size:
            return
        page += 1


def thread_states(repo, number):
    owner, name = repo.split("/")
    query = """query($owner:String!, $name:String!, $number:Int!, $after:String) {
      repository(owner:$owner,name:$name) { pullRequest(number:$number) {
        reviewThreads(first:100,after:$after) {
          nodes { id isResolved isOutdated comments(first:1) { nodes { databaseId } } }
          pageInfo { hasNextPage endCursor }
        }
      }}
    }"""
    args = [
        "graphql",
        "-f",
        "query=" + query,
        "-f",
        "owner=" + owner,
        "-f",
        "name=" + name,
        "-F",
        f"number={number}",
    ]
    cursor = []
    output = {}
    while True:
        data = gh(*args, *cursor)
        page = data["data"]["repository"]["pullRequest"]["reviewThreads"]
        for thread in page["nodes"]:
            comments = thread["comments"]["nodes"]
            if comments:
                output[str(comments[0]["databaseId"])] = {
                    k: thread[k] for k in ("id", "isResolved", "isOutdated")
                }
        if not page["pageInfo"]["hasNextPage"]:
            return output
        cursor = ["-f", "after=" + page["pageInfo"]["endCursor"]]


def collect(root, repo, n):
    base = f"repos/{repository(repo)}"
    pr = f"{base}/pulls/{n}"
    paths = {
        "comments": f"{base}/issues/{n}/comments",
        "timeline": f"{base}/issues/{n}/timeline",
        "reviews": f"{pr}/reviews",
        "inline": f"{pr}/comments",
        "commits": f"{pr}/commits",
        "files": f"{pr}/files",
    }
    meta = gh(pr)
    require_merged(meta)
    with ThreadPoolExecutor(max_workers=len(paths)) as pool:
        futures = {key: pool.submit(pages, path) for key, path in paths.items()}
        result = {key: job.result() for key, job in futures.items()}
    if len(flat(result["commits"])) < meta["commits"]:
        compare = pages(f"{base}/compare/{meta['base']['sha']}...{meta['head']['sha']}")
        result["commits"] = [p["commits"] for p in compare]
        if len(flat(result["commits"])) != meta["commits"]:
            raise ValueError("GitHub returned an incomplete PR commit list")
    states = thread_states(repo, n) if flat(result["inline"]) else {}
    inventory = {
        "threads": states,
        "repo": repo,
        "pr": meta,
        "pages": result,
        "endpoints": paths,
        "fetched_at": datetime.now(UTC).isoformat(),
    }
    inventory = scrub_json(inventory)
    save(evidence_path(root, repo, n) / "inventory.json", inventory)
    return inventory


def discussion_text(event):
    """Drop automation and standalone commands, retaining accompanying explanations."""
    if (event.get("actor") or "").endswith("[bot]"):
        return ""
    body = re.sub(r"<!--.*?-->", "", event["body"], flags=re.DOTALL)
    return re.sub(
        r"(?m)^/(?:run|approve|retest|assign|label)\b[^\n]*", "", body
    ).strip()


def events(inventory):
    output = []
    for kind in ("comments", "reviews", "inline"):
        for obj in flat(inventory["pages"][kind]):
            # Pending reviews have no public submission time.
            stamp = obj.get("submitted_at") or obj.get("created_at")
            if not stamp:
                continue
            parent = obj.get("in_reply_to_id")
            thread = (
                inventory.get("threads", {}).get(str(parent or obj["id"]))
                if kind == "inline"
                else None
            )
            output.append(
                {
                    "thread": thread,
                    "id": f"{kind}:{obj['id']}",
                    "kind": kind,
                    "time": stamp,
                    "updated": obj.get("updated_at"),
                    "actor": (obj.get("user") or {}).get("login"),
                    "url": obj["html_url"],
                    "body": obj.get("body") or "",
                    "parent": f"inline:{parent}" if parent else None,
                    "review_id": obj.get("pull_request_review_id"),
                    "path": obj.get("path"),
                    "line": obj.get("original_line"),
                    "sha": obj.get("original_commit_id") or obj.get("commit_id"),
                    "hunk": obj.get("diff_hunk"),
                    "state": obj.get("state"),
                }
            )
    return sorted(
        output, key=lambda e: (e["time"], int(e["id"].split(":")[1]), e["kind"])
    )


def timeline_order(discussion, commits, activity=()):
    """Use GitHub's event order, filling in notes available only through other endpoints."""
    times = {event["id"]: event["time"] for event in discussion}
    times.update(
        {"commit:" + c["sha"]: c["commit"]["committer"]["date"] for c in commits}
    )
    order = []
    matched = set()
    for item in activity:
        match item["event"]:
            case "committed":
                key = "commit:" + item["sha"]
            case "commented":
                key = f"comments:{item['id']}"
            case "reviewed":
                key = f"reviews:{item['id']}"
            case _:
                continue
        if key in times and key not in matched:
            order.append(key)
            matched.add(key)

    reviews = (
        {
            event["id"]: f"reviews:{event['review_id']}"
            for event in discussion
            if event["kind"] == "inline" and event["review_id"]
        }
        if matched
        else {}
    )
    for key in sorted(times.keys() - matched, key=lambda k: (times[k], k)):
        review = reviews.get(key)
        if review in matched and times[key] <= times[review]:
            position = order.index(review) + 1
            while position < len(order) and reviews.get(order[position]) == review:
                position += 1
        else:
            position = next(
                (i for i, item in enumerate(order) if times[item] > times[key]),
                len(order),
            )
        order.insert(position, key)
    return order


def task_root(path):
    parts = path.split("/")
    if parts[0] == "tasks" and len(parts) >= 5:
        return "/".join(parts[:4])
    if parts[0] in {"lite", "archive"} and len(parts) >= 3:
        return "/".join(parts[:2])
    return None


def task_paths(inventory):
    return sorted(
        {
            root
            for item in flat(inventory["pages"]["files"])
            if (root := task_root(item["filename"]))
        }
    )


def scrub(text):
    # Preserve stable provenance while removing expiring signed URL credentials.
    def replace(match):
        url = match.group()
        base, _, query = url.partition("?")
        if any(
            k in query.lower() for k in ("x-amz-signature=", "jwt=", "sig=", "token=")
        ):
            return base
        return url

    return re.sub(r'https?://[^\s<>"\)]+', replace, text)


def scrub_json(value):
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, list):
        return [scrub_json(item) for item in value]
    if isinstance(value, dict):
        return {key: scrub_json(item) for key, item in value.items()}
    return value
