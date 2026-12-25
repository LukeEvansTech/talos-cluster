"""Export accessible GitHub projects to per-repository gzip JSON lines, without logging their names."""

import functools
import gzip
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ACCOUNT = "LukeEvansTech"
ROOT = Path("/data")
TOKEN = Path("/secrets/GITHUB_TOKEN")
REVIEW = "id author { login } state body submittedAt updatedAt commit { oid }"
PULL = """
  id number title body state author { login } createdAt updatedAt closedAt mergedAt
  baseRefName baseRefOid headRefName headRefOid mergeCommit { oid } mergedBy { login }
  isDraft url
"""
PAGE = "pageInfo { hasNextPage endCursor }"


class BackupError(RuntimeError):
    """A safe diagnostic containing no API response bodies, account names or request URLs."""


def reason(error):
    """Keep transport and third-party exceptions out of the logs."""
    return str(error) if isinstance(error, BackupError) else type(error).__name__


@functools.cache
def excluded_owner():
    """The mirror uses the login, while GitHub reports partial SSO access by numeric ID."""
    raw = Path("/secrets/GITHUB_EXCLUDED_ORG_ID").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[1-9][0-9]*", raw):
        raise BackupError("Invalid exclusion ID")
    return int(raw)


def check_access(header):
    """Only the explicitly excluded organisation may be absent from GitHub results."""
    if not header:
        return
    match = re.fullmatch(r"partial-results;\s*organizations=([0-9]+)", header)
    if not match or int(match[1]) != excluded_owner():
        raise BackupError("Incomplete GitHub SSO access")


def retry_delay(headers, attempt):
    """Honor GitHub's retry window without waiting indefinitely on a bad timestamp."""
    delay = 5 * 2**attempt
    retry = headers.get("Retry-After", "")
    reset = headers.get("X-RateLimit-Reset", "")
    if retry.isdecimal():
        delay = max(delay, int(retry))
    if headers.get("X-RateLimit-Remaining") == "0" and reset.isdecimal():
        delay = max(delay, int(reset) - int(time.time()) + 1)
    return min(delay, 3601)


def request(path, payload=None):
    """Use only fixed GitHub endpoints and keep credentials, URLs and error bodies out of logs."""
    headers = {"User-Agent": "metadata-backup"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request("https://api.github.com" + path, headers=headers, data=data)
    req.add_unredirected_header("Authorization", "Bearer " + TOKEN.read_text(encoding="utf-8").strip())
    for attempt in range(5):
        retry_headers = {}
        try:
            with urllib.request.urlopen(req, timeout=90) as response:
                check_access(response.headers.get("X-GitHub-SSO"))
                result = json.load(response)
                if payload is None or not result.get("errors"):
                    return result, response.headers
                retry_headers = response.headers
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code not in (403, 429, 500, 502, 503, 504):
                raise BackupError(f"GitHub HTTP {exc.code}") from None
            retry_headers = exc.headers
        except (OSError, ValueError, http.client.IncompleteRead):
            pass
        if attempt < 4:
            time.sleep(retry_delay(retry_headers, attempt))
    raise BackupError("GitHub request failed after retries")


def pages(path):
    """Follow REST pagination without forwarding the token to a supplied link."""
    separator = "&" if "?" in path else "?"
    position = "page=1"
    for page in range(2, 10002):
        items, headers = request(f"{path}{separator}per_page=100&{position}")
        if not isinstance(items, list):
            raise ValueError("Unexpected list response")
        yield from items
        link = headers.get("Link", "")
        if 'rel="next"' not in link:
            return
        # GitHub answers 422 to page numbers near 10,000 issues, so prefer its cursor when it gives one.
        cursor = re.search(r'[?&]after=([^&>]+)[^>]*>; rel="next"', link)
        position = f"after={cursor[1]}" if cursor else f"page={page}"
    raise BackupError("Pagination limit exceeded")


def comments(base):
    """GitHub ends this list at 30,000 comments without an error, so ask again from the last one seen."""
    seen = set()
    since = "1970-01-01T00:00:00Z"
    while since:
        start, since = since, None
        for item in pages(f"{base}/issues/comments?sort=created&direction=asc&since={start}"):
            if item["id"] not in seen:
                seen.add(item["id"])
                since = item["created_at"]
                yield item


def inventory():
    """Scope by owner so other people's forks and unrelated stars stay out."""
    if request("/user")[0]["login"] != ACCOUNT:
        raise ValueError("Unexpected GitHub account")
    excluded = excluded_owner()
    repos = {}
    for repo in pages("/user/repos?affiliation=owner,collaborator,organization_member"):
        if repo["owner"]["id"] != excluded and (not repo["fork"] or repo["owner"]["login"] == ACCOUNT):
            repos[repo["id"]] = repo
    if not any(r["private"] and r["owner"]["login"] == ACCOUNT for r in repos.values()):
        raise ValueError("No private account repositories visible")
    return repos


def connection(node, kind, field, fields, cursor=None):
    """Page both the PR connection and any overflowing review connections."""
    query = (
        "query($id: ID!, $after: String) { node(id: $id) { ... on "
        + kind
        + " { items: "
        + field
        + "(first: 100, after: $after) { nodes { "
        + fields
        + " } "
        + PAGE
        + " } } } }"
    )
    while True:
        response, _ = request("/graphql", {"query": query, "variables": {"id": node, "after": cursor}})
        items = response["data"]["node"]["items"]
        yield from items["nodes"]
        if not items["pageInfo"]["hasNextPage"]:
            return
        cursor = items["pageInfo"]["endCursor"]
        if not cursor:
            raise ValueError("Missing GraphQL cursor")


def records(repo):
    """REST issues include PR labels and assignees. Reviews require the separate PR connection."""
    yield "repository", repo
    base = "/repositories/" + str(repo["id"])
    for path in ("issues?state=all&sort=created&direction=asc", "pulls/comments", "releases"):
        for item in pages(base + "/" + path):
            yield path.partition("?")[0], item
    for item in comments(base):
        yield "issues/comments", item
    fields = PULL + " reviews(first: 20) { nodes { " + REVIEW + " } " + PAGE + " }"
    for pull in connection(repo["node_id"], "Repository", "pullRequests", fields):
        reviews = pull.pop("reviews")
        pull["reviews"] = reviews["nodes"]
        if reviews["pageInfo"]["hasNextPage"]:
            pull["reviews"].extend(
                connection(pull["id"], "PullRequest", "reviews", REVIEW, reviews["pageInfo"]["endCursor"])
            )
        yield "pulls", pull


def publish(partial, final):
    """Flush completed data before switching the name visible to volume snapshots."""
    with partial.open("r+b") as stream:
        os.fsync(stream.fileno())
    partial.replace(final)


def export(repo):
    """A failed request must leave the previous complete archive intact."""
    final = ROOT / f"{repo['id']}.jsonl.gz"
    partial = final.with_suffix(".partial")
    count = 0
    try:
        with gzip.open(partial, "wt", encoding="utf-8", compresslevel=5) as stream:
            for kind, item in records(repo):
                stream.write(json.dumps({"type": kind, "data": item}, separators=(",", ":")) + "\n")
                count += 1
        publish(partial, final)
        return count
    finally:
        partial.unlink(missing_ok=True)


def main():
    """Keep the last inventory until every selected repository has been exported."""
    os.umask(0o077)
    repos = inventory()
    count = 0
    failures = 0
    for index, repo in enumerate(repos.values(), 1):
        try:
            count += export(repo)
        except Exception as error:  # pylint: disable=broad-exception-caught
            failures += 1
            print(f"Export {index} failed ({reason(error)})", flush=True)
        print(f"Processed {index}/{len(repos)} repositories, {count} records", flush=True)
    if failures:
        raise BackupError("Incomplete export")
    partial = ROOT / "inventory.partial"
    partial.write_text(json.dumps({k: v["full_name"] for k, v in repos.items()}), encoding="utf-8")
    publish(partial, ROOT / "inventory.json")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # pylint: disable=broad-exception-caught
        sys.exit(f"Metadata backup failed ({reason(error)})")
