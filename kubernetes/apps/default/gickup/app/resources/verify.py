"""Check the Git objects actually fetched by asynchronous Forgejo mirrors."""

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import metadata  # pylint: disable=import-error

TARGETS = Path("/tmp/targets.json")
HEADS = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Repository { id nameWithOwner isEmpty defaultBranchRef { target { oid } } }
  }
}
"""


def capture():
    """Sample GitHub before the fetch so active projects can keep advancing during verification."""
    repos = metadata.inventory()
    stars = list(metadata.pages(f"/users/{metadata.ACCOUNT}/starred"))
    if not stars:
        raise ValueError("Unexpected empty star list")
    # Match the anonymous star pass in configmap.yaml, including Forgejo's owner-name exception.
    for repo in stars:
        if repo["owner"]["login"] != metadata.ACCOUNT and not repo["fork"] and repo["name"] != "deluge-unrar":
            repos[repo["id"]] = repo
    ids = [r["node_id"] for r in repos.values()]
    targets = {}
    for start in range(0, len(ids), 25):
        group = ids[start : start + 25]
        response, _ = metadata.request("/graphql", {"query": HEADS, "variables": {"ids": group}})
        nodes = response["data"]["nodes"]
        missing = len(group) - sum(bool(node) for node in nodes)
        unresolved = 0
        for node in nodes:
            if not node:
                continue
            oid = ((node["defaultBranchRef"] or {}).get("target") or {}).get("oid")
            if not node["isEmpty"] and not oid:
                unresolved += 1
                continue
            targets[node["nameWithOwner"]] = None if node["isEmpty"] else oid
        if missing or unresolved or len(nodes) != len(group):
            print(f"Batch {start // 25 + 1}: missing {missing}, unresolved default branches {unresolved}", flush=True)
            raise ValueError("Incomplete repository list")
    if len(targets) != len(ids):
        raise ValueError("Unexpected duplicate repository")
    return targets


def present(name, oid, token):
    """For empty repositories there is no commit to check."""
    url = "http://forgejo-http:3000/api/v1/repos/" + urllib.parse.quote(name)
    if oid:
        url += "/git/commits/" + oid
    req = urllib.request.Request(url, headers={"Authorization": "token " + token})
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            data = json.load(response)
            return data["sha"] == oid if oid else data["mirror"] and data["private"]
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in (404, 408, 409, 429) or 500 <= exc.code < 600:
            return False
        raise
    except OSError:
        return False


def verify():
    """Allow the asynchronous fetch queue to drain before failing the Job."""
    pending = json.loads(TARGETS.read_text(encoding="utf-8"))
    if not pending:
        raise ValueError("Missing targets")
    token = Path("/token/forgejo").read_text(encoding="utf-8").strip()
    total = len(pending)
    for delay in (15, 30, 60, 120, 180):
        time.sleep(delay)
        pending = {name: oid for name, oid in pending.items() if not present(name, oid, token)}
        print(f"Verified {total - len(pending)}/{total} repositories", flush=True)
        if not pending:
            return
    raise RuntimeError("Missing mirror commits")


def main(mode):
    """An inventory outage must not block the sync. The final check still fails without targets."""
    try:
        if mode == "capture":
            TARGETS.write_text(json.dumps(capture()), encoding="utf-8")
        else:
            verify()
    except Exception as error:  # pylint: disable=broad-exception-caught
        print(f"Mirror check failed ({type(error).__name__})")
        return 0 if mode == "capture" else 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
