"""Release discovery never returns a partial history and never leaks the token off-host."""

from __future__ import annotations

import http.client
import json
import urllib.error
from email.message import Message

import pytest

from harness_compat.adapters import _registries


def test_only_canonical_stable_releases_survive_ascending_and_unique() -> None:
    found = _registries.stable_ascending(
        ["1.10.0", "1.2.0", "1.2.0", "1.2.0-beta.1", "01.2.3", "v1.0.0", "2.0", "0.9.9"]
    )

    assert found == ["0.9.9", "1.2.0", "1.10.0"]


def test_every_tag_is_looked_up_and_only_a_published_stable_release_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tags = [f"rust-v0.{n}.0" for n in range(150)]
    published = {"isDraft": False, "isPrerelease": False}
    releases = {
        "rust-v0.1.0": None,  # tagged, never released
        "rust-v0.2.0": {"isDraft": True, "isPrerelease": False},
        "rust-v0.120.0": {"isDraft": False, "isPrerelease": True},
    }
    batches: list[int] = []
    refusal: dict | None = None

    def post(url: str, payload: dict) -> str:
        assert url == "https://api.github.com/graphql"
        variables = dict(payload["variables"])
        assert (variables.pop("owner"), variables.pop("name")) == ("openai", "codex")
        for alias in variables:  # each alias reads its own tag
            assert f"${alias}: String!" in payload["query"]
            assert f"{alias}: release(tagName: ${alias})" in payload["query"]
        batches.append(len(variables))
        if refusal and len(batches) > 1:
            return json.dumps(refusal)
        found = {alias: releases.get(tag, published) for alias, tag in variables.items()}
        return json.dumps({"data": {"repository": found}})

    monkeypatch.setattr(_registries, "_post_json", post)

    found = _registries.github_published_releases("openai/codex", tags)

    assert batches == [100, 50]
    assert found == set(tags) - set(releases)

    # A refusal after a successful batch still returns nothing partial.
    batches.clear()
    refusal = {"data": None, "errors": [{"type": "RATE_LIMITED"}]}
    with pytest.raises(urllib.error.URLError, match="RATE_LIMITED"):
        _registries.github_published_releases("openai/codex", tags)
    assert batches == [100, 50]


def test_pypi_keeps_yanked_and_unavailable_stable_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = {
        "releases": {
            "1.0.0": [{"yanked": False}],
            "1.1.0": [{"yanked": True}],
            "1.2.0": [],
            "1.3.0": [{"yanked": True}, {"yanked": False}],
            "1.4.0rc1": [{"yanked": False}],
        }
    }
    monkeypatch.setattr(_registries, "_get", lambda url, headers=None: json.dumps(document))

    assert _registries.pypi_versions("mistral-vibe") == ["1.0.0", "1.1.0", "1.2.0", "1.3.0"]


def test_npm_scoped_packages_are_queried_with_their_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []

    def get(url: str, headers: object = None) -> str:
        urls.append(url)
        return json.dumps({"versions": {"2.0.1": {}, "2.0.0-rc.1": {}}})

    monkeypatch.setattr(_registries, "_get", get)

    assert _registries.npm_versions("@opencode/cli") == ["2.0.1"]
    assert urls == ["https://registry.npmjs.org/@opencode%2Fcli"]


def test_the_token_is_sent_to_the_github_api_and_nowhere_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, dict]] = []

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b"[]"

    def urlopen(request: object, timeout: float) -> Response:
        sent.append((request.full_url, dict(request.header_items())))  # type: ignore[attr-defined]
        return Response()

    monkeypatch.setattr(_registries.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("GITHUB_TOKEN", "secret")

    _registries._get("https://api.github.com/repos/o/r/releases")
    _registries._get("https://registry.npmjs.org/pkg")
    # GraphQL refuses anonymous callers: without the token codex discovery fails.
    _registries._post_json("https://api.github.com/graphql", {})

    assert sent[0][1]["Authorization"] == "Bearer secret"
    assert "Authorization" not in sent[1][1]
    assert sent[2][1]["Authorization"] == "Bearer secret"


class _Dropping:
    """A response whose body keeps cutting off for the first ``drops`` reads."""

    def __init__(self, drops: int) -> None:
        self.drops = drops

    def __enter__(self) -> _Dropping:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        if self.drops:
            self.drops -= 1
            raise http.client.IncompleteRead(b"[", 27_000_000)
        return b"[]"


def test_a_dropped_transfer_is_retried_but_a_persistent_one_still_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = _Dropping(drops=2)
    monkeypatch.setattr(_registries.urllib.request, "urlopen", lambda request, timeout: response)

    assert _registries._get("https://api.github.com/repos/o/r/releases") == "[]"

    response.drops = _registries._ATTEMPTS
    with pytest.raises(http.client.IncompleteRead):
        _registries._get("https://api.github.com/repos/o/r/releases")


def test_timeouts_and_server_errors_are_retried_but_client_errors_are_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://api.github.com/graphql"
    outcomes: list[Exception | None] = []

    def urlopen(request: object, timeout: float) -> _Dropping:
        if outcome := outcomes.pop(0):
            raise outcome
        return _Dropping(drops=0)

    def status(code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(url, code, "refused", Message(), None)

    monkeypatch.setattr(_registries.urllib.request, "urlopen", urlopen)

    # urlopen wraps a connect timeout in URLError but raises a read timeout bare.
    outcomes[:] = [status(504), urllib.error.URLError(TimeoutError("connect")), None]
    assert _registries._post_json(url, {}) == "[]"
    outcomes[:] = [TimeoutError("read"), None]
    assert _registries._get(url) == "[]"

    outcomes[:] = [status(502)] * _registries._ATTEMPTS + [None]
    with pytest.raises(urllib.error.HTTPError, match="502"):
        _registries._post_json(url, {})
    assert outcomes == [None]

    outcomes[:] = [status(401), None]
    with pytest.raises(urllib.error.HTTPError, match="401"):
        _registries._post_json(url, {})
    assert outcomes == [None]
