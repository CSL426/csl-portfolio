"""Workload Identity Federation for the Claude API (no network, no metadata server)."""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable
from types import TracebackType

import pytest
from anthropic import AsyncAnthropic, WorkloadIdentityCredentials
from server.agents.claude import ClaudeAgent
from server.core.config import Settings
from server.integrations import claude_auth

_CALLER = "caller@example.iam.gserviceaccount.com"


def _federated(**extra: str | None) -> Settings:
    values: dict[str, str | None] = {
        "anthropic_federation_rule_id": "fdrl_test",
        "anthropic_organization_id": "org-test",
        "anthropic_service_account_id": "svac_test",
        "anthropic_workspace_id": "wrkspc_test",
        "claude_gcp_service_account": _CALLER,
        **extra,
    }
    return Settings().model_copy(update=values)


class _Response:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _Response:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None


def _fake_urlopen(
    calls: list[urllib.request.Request],
) -> Callable[[urllib.request.Request, float], _Response]:
    def urlopen(request: urllib.request.Request, timeout: float) -> _Response:
        calls.append(request)
        if request.full_url.endswith("/token"):
            return _Response(b'{"access_token": "google-access", "expires_in": 3599}')
        if "generateIdToken" in request.full_url:
            return _Response(b'{"token": "caller-id-token"}')
        return _Response(b"runtime-id-token\n")

    return urlopen


def test_federation_is_off_without_its_settings() -> None:
    settings = _federated(anthropic_federation_rule_id=None)
    assert not settings.claude_federation_configured
    assert claude_auth.workload_identity_credentials(settings) is None


def test_federation_counts_as_configured_without_a_key() -> None:
    settings = _federated(anthropic_api_key=None)
    assert settings.claude_federation_configured
    assert settings.claude_configured


def test_federation_credentials_carry_the_console_ids() -> None:
    credentials = claude_auth.workload_identity_credentials(_federated())
    assert isinstance(credentials, WorkloadIdentityCredentials)
    assert credentials._federation_rule_id == "fdrl_test"
    assert credentials._organization_id == "org-test"
    assert credentials._service_account_id == "svac_test"
    assert credentials._workspace_id == "wrkspc_test"


def test_federation_replaces_the_key_and_drops_the_workspace_header() -> None:
    agent = ClaudeAgent()
    agent.settings = _federated(anthropic_api_key="test-key")
    client = agent._ensure_client()
    assert isinstance(client, AsyncAnthropic)
    assert isinstance(client.credentials, WorkloadIdentityCredentials)
    assert client.api_key is None
    assert "anthropic-workspace-id" not in client.default_headers
    assert client.timeout == 15.0
    assert client.max_retries == 1


def test_id_token_for_another_account_goes_through_iam_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[urllib.request.Request] = []
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen(calls))
    assert claude_auth.google_id_token(_CALLER) == "caller-id-token"
    metadata, iam = calls
    assert metadata.get_header("Metadata-flavor") == "Google"
    assert iam.full_url == (
        f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{_CALLER}:generateIdToken"
    )
    assert iam.get_header("Authorization") == "Bearer google-access"
    assert isinstance(iam.data, bytes)
    assert json.loads(iam.data) == {"audience": "https://api.anthropic.com", "includeEmail": True}


def test_id_token_for_the_runtime_account_comes_from_the_metadata_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[urllib.request.Request] = []
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen(calls))
    assert claude_auth.google_id_token() == "runtime-id-token"
    (request,) = calls
    assert "/identity?audience=https%3A%2F%2Fapi.anthropic.com&format=full" in request.full_url
