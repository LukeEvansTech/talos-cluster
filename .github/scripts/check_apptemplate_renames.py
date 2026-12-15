#!/usr/bin/env python3
"""Fail if a change to an app-template HelmRelease renames an object it already rendered.

app-template names an object after the release while it is the only enabled entry of its kind,
and appends `-<identifier>` once there are two. Adding a second `route:` to garage renamed the
S3 route `garage` to `garage-app`: Helm deletes the old object and creates the new one, a gap
for every client and a fresh object for anything keyed by name. Removing the second entry
renames the survivor back the same way. Neither shows in the diff of values.

Rule (bjw-s common `determineResourceNameFromValues`): `forceRename` wins; otherwise the release
name, `-<identifier>` appended when more than one entry of the kind is enabled (or
`global.alwaysAppendIdentifierToResourceName`), unless the name already ends in it or equals it.
An identifier present on both sides whose computed name changes is reported. Fix: set
`forceRename` on the existing entry to the name it had.

A deliberate rename goes in ALLOWLIST: the text between `::error::` and the first "; ", with a
reason. It holds both names, so an entry left behind after the merge accepts no other rename. A
name this check cannot evaluate has no old name to match on, so it cannot be allowlisted.

Run locally:  python3 .github/scripts/check_apptemplate_renames.py --diff-base origin/main
"""

from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys

import yaml  # pylint: disable=import-error  # on the runner image; not in the linter's env

KINDS = (
    "controllers",
    "service",
    "route",
    "ingress",
    "serviceMonitor",
    "podMonitor",
    "configMaps",
    "secrets",
    "persistence",
    "serviceAccount",
    "networkpolicies",
    "rawResources",
)

# "path: release: kind.identifier renders as 'new', was 'old'": reason
ALLOWLIST: dict[str, str] = {}

yaml.SafeLoader.add_multi_constructor("", lambda _loader, _suffix, _node: None)


def _release(doc: dict) -> tuple[str, str, dict]:
    """Return (release name, chart fullname, values), following bjw-s `chart.names.fullname`."""
    spec = doc.get("spec") or {}
    values = spec.get("values") or {}
    glob = values.get("global") or {}
    release = spec.get("releaseName") or (doc.get("metadata") or {}).get("name", "")
    override = glob.get("fullnameOverride") or values.get("fullnameOverride")
    if override:
        return release, str(override), values
    # app-template sets global.nameOverride to the release name when unset, which outranks the
    # top-level nameOverride, so only the global one can change the name.
    name = glob.get("nameOverride")
    if name and str(name) not in release:
        return release, f"{release}-{name}", values
    return release, release, values


def _render(value: object, release: str) -> str:
    return str(value).replace("{{ .Release.Name }}", release)


def names(doc: dict) -> dict[tuple[str, str], str]:
    """Map (kind, identifier) to the object name app-template renders for it."""
    release, fullname, values = _release(doc)
    always = bool((values.get("global") or {}).get("alwaysAppendIdentifierToResourceName"))
    out: dict[tuple[str, str], str] = {}
    for kind in KINDS:
        entries = values.get(kind)
        if not isinstance(entries, dict):
            continue
        enabled = {
            k: v or {}
            for k, v in entries.items()
            if isinstance(v or {}, dict) and (v or {}).get("enabled", True) is not False
        }
        if kind == "persistence":
            # Only chart-created claims are named this way; mounts of other types are not objects.
            enabled = {
                k: v
                for k, v in enabled.items()
                if v.get("type", "persistentVolumeClaim") == "persistentVolumeClaim" and not v.get("existingClaim")
            }
        for ident, item in enabled.items():
            forced = item.get("forceRename")
            if forced:
                name = _render(forced, release)
            else:
                name = fullname
                if item.get("prefix") and _render(item["prefix"], release) != name:
                    name = f"{_render(item['prefix'], release)}-{name}"
                if (len(enabled) > 1 or always) and ident != name and not name.endswith(f"-{ident}"):
                    name = f"{name}-{ident}"
                if item.get("suffix") and not name.endswith(f"-{_render(item['suffix'], release)}"):
                    name = f"{name}-{_render(item['suffix'], release)}"
            out[(kind, ident)] = name.lower()
    return out


def _helmreleases(text: str) -> dict[str, dict]:
    found = {}
    for doc in yaml.safe_load_all(text):
        if isinstance(doc, dict) and doc.get("kind") == "HelmRelease":
            found[(doc.get("metadata") or {}).get("name", "")] = doc
    return found


def renames(base_text: str, head_text: str, chart_urls: dict[str, str] | None = None) -> list[str]:
    """Return one line per object whose rendered name changes between the two file versions.

    chart_urls maps an OCIRepository name to its url; when given, releases whose chart is not
    app-template are skipped, since other charts read the same keys differently.
    """
    base, head = _helmreleases(base_text), _helmreleases(head_text)
    problems = []
    for release in sorted(base.keys() & head.keys()):
        if chart_urls is not None and not is_app_template(head[release], chart_urls):
            continue
        before, after = names(base[release]), names(head[release])
        for key in sorted(before.keys() & after.keys()):
            kind, ident = key
            if "{{" in before[key] + after[key]:
                problems.append(
                    f"{release}: {kind}.{ident} names itself with a template this check cannot evaluate "
                    f"('{after[key]}'); use a literal or {{{{ .Release.Name }}}}"
                )
            elif before[key] != after[key]:
                problems.append(
                    f"{release}: {kind}.{ident} renders as '{after[key]}', was '{before[key]}'; "
                    f'set forceRename: "{before[key]}" to keep it'
                )
    return problems


def unaccepted(problems: list[str], allowlist: dict[str, str]) -> list[str]:
    """Drop the renames whose text before the first "; " is an allowlist key."""
    # Only the cannot-evaluate message contains "{{"; a computed rename never does.
    return [line for line in problems if "{{" in line or line.split("; ", 1)[0] not in allowlist]


def is_app_template(doc: dict, chart_urls: dict[str, str]) -> bool:
    """True when the HelmRelease's chart is app-template, by chartRef, inline OCI URL or chart name."""
    spec = doc.get("spec") or {}
    ref = spec.get("chartRef") or {}
    if ref.get("kind") == "OCIRepository":
        return "app-template" in chart_urls.get(ref.get("name", ""), "")
    chart = spec.get("chart") or {}
    if chart.get("kind") == "OCIRepository":
        return "app-template" in (chart.get("spec") or {}).get("url", "")
    return (chart.get("spec") or {}).get("chart") == "app-template"


def _chart_urls(directory: pathlib.Path) -> dict[str, str]:
    urls = {}
    for path in directory.glob("*.y*ml"):
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if isinstance(doc, dict) and doc.get("kind") == "OCIRepository":
                urls[(doc.get("metadata") or {}).get("name", "")] = (doc.get("spec") or {}).get("url", "")
    return urls


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def main() -> int:
    """Compare every changed HelmRelease against the diff base; exit 1 on a rename."""
    parser = argparse.ArgumentParser(description="Fail on an app-template HelmRelease change that renames an object.")
    parser.add_argument("--diff-base", help="git ref to compare against; without it there is nothing to compare")
    args = parser.parse_args()
    if not args.diff_base:
        print("app-template renames: no --diff-base, nothing to compare")
        return 0
    # Moved files too (R), compared against their old path, so a move cannot hide a rename.
    status = _git("diff", "--name-status", "-M", "--diff-filter=MR", args.diff_base, "--", "kubernetes/")
    changed = [(f[1], f[-1]) for f in (line.split("\t") for line in status.splitlines()) if len(f) >= 2]
    problems = []
    for old_path, path in changed:
        if not path.endswith((".yaml", ".yml")):
            continue
        # The working tree, so a local run also sees uncommitted edits; in CI it equals HEAD.
        head_text = pathlib.Path(path).read_text(encoding="utf-8")
        if "kind: HelmRelease" not in head_text:
            continue
        urls = _chart_urls(pathlib.Path(path).parent)
        for line in renames(_git("show", f"{args.diff_base}:{old_path}"), head_text, urls):
            problems.append(f"{path}: {line}")
    found = len(problems)
    problems = unaccepted(problems, ALLOWLIST)
    for line in problems:
        print(f"::error::{line}")
    print(
        f"app-template renames: {len(changed)} changed file(s), {found} rename(s), {found - len(problems)} allowlisted"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
