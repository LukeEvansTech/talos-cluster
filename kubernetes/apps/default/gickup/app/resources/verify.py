"""Check the Git objects actually fetched by asynchronous Forgejo mirrors."""

import http.client
import json
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import metadata  # pylint: disable=import-error

CONFIG = Path("/secrets/conf.yml")
TARGETS = Path("/tmp/targets.json")
HEADS = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Repository { id nameWithOwner isEmpty defaultBranchRef { target { oid } } }
  }
}
"""


def validate_exclusion():
    """Stop before mirroring if an organisation rename made the configured login stale."""
    owner = metadata.excluded_owner()
    org, _ = metadata.request(f"/user/{owner}")
    login = org.get("login")
    if org.get("id") != owner or org.get("type") != "Organization" or not login:
        raise metadata.BackupError("Cannot validate excluded organisation")
    lines = [line.strip() for line in CONFIG.read_text(encoding="utf-8").splitlines()]
    if lines.count(f'- "{login}"') != 2:
        raise metadata.BackupError("Check both configured organisation exclusions")


def capture():
    """Sample GitHub before the fetch so active projects can keep advancing during verification."""
    repos = metadata.inventory()
    stars = list(metadata.pages(f"/users/{metadata.ACCOUNT}/starred"))
    if not stars:
        raise ValueError("Unexpected empty star list")
    # Match the anonymous star pass in externalsecret.yaml, including Forgejo's owner-name exception.
    excluded = metadata.excluded_owner()
    for repo in stars:
        if repo["owner"]["id"] == excluded:
            continue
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


def forgejo(url, token):
    """Keep the token off redirected requests."""
    req = urllib.request.Request(url)
    req.add_unredirected_header("Authorization", "token " + token)
    with urllib.request.urlopen(req, timeout=15) as response:
        return json.load(response)


def present(name, oid, token):
    """A commit in a public repository or a regular clone is not a private mirror."""
    url = "http://forgejo-http:3000/api/v1/repos/" + urllib.parse.quote(name)
    try:
        repo = forgejo(url, token)
        if not (repo["mirror"] and repo["private"]):
            return False
        if oid is None:
            return True
        commit = forgejo(url + "/git/commits/" + oid + "?stat=false&verification=false&files=false", token)
        return commit["sha"] == oid
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in (404, 408, 409, 429) or 500 <= exc.code < 600:
            return False
        raise
    except (OSError, json.JSONDecodeError, http.client.IncompleteRead):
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
    raise metadata.BackupError("Missing mirror commits")


def deadline(_signum, _frame):
    """A rate-limit reset or hundreds of socket timeouts can otherwise stall later backups."""
    raise metadata.BackupError("Mirror check deadline exceeded")


def main(mode):
    """Only permit an unverified sync after the privacy check has succeeded."""
    can_sync = False
    signal.signal(signal.SIGALRM, deadline)
    try:
        if mode == "capture":
            signal.alarm(180)
            validate_exclusion()
            can_sync = True
            TARGETS.write_text(json.dumps(capture()), encoding="utf-8")
        else:
            signal.alarm(1200)
            verify()
    except Exception as error:  # pylint: disable=broad-exception-caught
        print(f"Mirror check failed ({metadata.reason(error)})")
        return 0 if can_sync else 1
    finally:
        signal.alarm(0)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
