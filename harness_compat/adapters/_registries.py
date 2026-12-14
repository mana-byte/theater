"""Upstream release discovery over public registries: stdlib only, and never partial."""

from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from urllib.parse import quote

from theater.version_policy import version_key

_TIMEOUT_SECONDS = 30.0
_ATTEMPTS = 3
_GITHUB_API = "https://api.github.com/"
_TAGS_PER_QUERY = 100


def _headers(url: str, headers: Mapping[str, str] | None) -> dict[str, str]:
    sent = {"User-Agent": "theater-harness-compat", **(headers or {})}
    # The runner's token buys rate limit and GraphQL access, and goes only to the API host.
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and url.startswith(_GITHUB_API):
        sent["Authorization"] = f"Bearer {token}"
    return sent


def _post_json(url: str, payload: Mapping[str, object]) -> str:
    data = json.dumps(payload).encode("utf-8")
    headers = _headers(url, {"Content-Type": "application/json"})
    return _send(urllib.request.Request(url, data=data, headers=headers))


def _get(url: str, headers: Mapping[str, str] | None = None) -> str:
    return _send(urllib.request.Request(url, headers=_headers(url, headers)))


def _send(request: urllib.request.Request) -> str:
    """Retry a dropped or stalled transfer and a server error a bounded number of times."""
    for _ in range(_ATTEMPTS - 1):
        try:
            return _read(request)
        except (http.client.IncompleteRead, TimeoutError):
            continue
        except urllib.error.HTTPError as error:
            if error.code < 500:
                raise
        except urllib.error.URLError as error:
            if not isinstance(error.reason, TimeoutError):  # urlopen wraps connect timeouts
                raise
    return _read(request)


def _read(request: urllib.request.Request) -> str:
    with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
        return response.read().decode("utf-8")


def stable_ascending(versions: Iterable[str]) -> list[str]:
    """The canonical stable MAJOR.MINOR.PATCH releases among ``versions``, ascending, unique."""
    stable: set[str] = set()
    for version in versions:
        try:
            version_key(version)
        except ValueError:
            continue
        stable.add(version)
    return sorted(stable, key=version_key)


def npm_versions(package: str) -> list[str]:
    """Stable releases of an npm package (scoped names allowed), ascending."""
    url = f"https://registry.npmjs.org/{quote(package, safe='@')}"
    document = json.loads(_get(url, {"Accept": "application/vnd.npm.install-v1+json"}))
    return stable_ascending(document.get("versions", {}))


def pypi_versions(package: str) -> list[str]:
    """Every listed stable PyPI release, including yanked or unavailable distributions."""
    document = json.loads(_get(f"https://pypi.org/pypi/{quote(package)}/json"))
    return stable_ascending(document.get("releases", {}))


def github_published_releases(repo: str, tags: Sequence[str]) -> set[str]:
    """The ``tags`` of ``owner/name`` that carry a published, non-prerelease GitHub release.

    Each tag is looked up by name: the REST release listing embeds every asset and times out on
    openai/codex, and the GraphQL listing stops at 1,000 releases.
    """
    owner, name = repo.split("/")
    published: set[str] = set()
    for start in range(0, len(tags), _TAGS_PER_QUERY):
        chunk = tags[start : start + _TAGS_PER_QUERY]
        batch = {f"t{index}": tag for index, tag in enumerate(chunk)}
        params = "".join(f", ${alias}: String!" for alias in batch)
        fields = " ".join(f"{a}: release(tagName: ${a}) {{ isDraft isPrerelease }}" for a in batch)
        query = (
            f"query($owner: String!, $name: String!{params}) "
            f"{{ repository(owner: $owner, name: $name) {{ {fields} }} }}"
        )
        variables = {"owner": owner, "name": name, **batch}
        reply = json.loads(
            _post_json(f"{_GITHUB_API}graphql", {"query": query, "variables": variables})
        )
        if reply.get("errors") or not reply.get("data"):
            # GraphQL reports refusals such as rate limits inside a 200 reply.
            raise urllib.error.URLError(f"GitHub GraphQL refused: {reply.get('errors')}")
        found = reply["data"]["repository"]
        for alias, tag in batch.items():
            release = found[alias]  # null when the tag has no release
            if release and not release["isDraft"] and not release["isPrerelease"]:
                published.add(tag)
    return published
