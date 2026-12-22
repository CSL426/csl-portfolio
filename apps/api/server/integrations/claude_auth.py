"""Sign in to the Claude API with Workload Identity Federation instead of an API key.

Off unless ANTHROPIC_FEDERATION_RULE_ID and ANTHROPIC_ORGANIZATION_ID are set, so the
API-key path keeps working until those are added to the Cloud Run service.

On Cloud Run the service keeps its own runtime service account. When
CLAUDE_GCP_SERVICE_ACCOUNT names another account (the one the Console rule matches),
this asks Google for an ID token for that account; the runtime account needs
roles/iam.serviceAccountOpenIdTokenCreator on it. Without that variable the ID token
is the runtime account's own, from the metadata server.

Standard library only: the SDK caches the Claude token and calls the provider only
when it needs a new one (about every two hours), in a worker thread.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from anthropic import WorkloadIdentityCredentials

    from server.core.config import Settings

AUDIENCE: Final = "https://api.anthropic.com"
_METADATA: Final = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default"
)
_GENERATE_ID_TOKEN: Final = (
    "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{}:generateIdToken"
)
_TIMEOUT_SECONDS: Final = 10


def _read(request: urllib.request.Request) -> bytes:
    with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
        body: bytes = response.read()
    return body


def google_id_token(service_account: str | None = None) -> str:
    """A Google ID token for the Claude API, for service_account or the runtime account."""
    metadata = {"Metadata-Flavor": "Google"}
    if not service_account:
        query = urllib.parse.urlencode({"audience": AUDIENCE, "format": "full"})
        url = f"{_METADATA}/identity?{query}"
        return _read(urllib.request.Request(url, headers=metadata)).decode().strip()
    token_url = f"{_METADATA}/token"
    access = str(
        json.loads(_read(urllib.request.Request(token_url, headers=metadata)))["access_token"]
    )
    request = urllib.request.Request(
        _GENERATE_ID_TOKEN.format(urllib.parse.quote(service_account, safe="@.")),
        data=json.dumps({"audience": AUDIENCE, "includeEmail": True}).encode(),
        headers={"Authorization": f"Bearer {access}", "Content-Type": "application/json"},
        method="POST",
    )
    return str(json.loads(_read(request))["token"])


def workload_identity_credentials(
    settings: Settings, token_provider: Callable[[], str] | None = None
) -> WorkloadIdentityCredentials | None:
    """Credentials from the settings, or None when federation isn't set up."""
    if not (settings.anthropic_federation_rule_id and settings.anthropic_organization_id):
        return None
    from anthropic import WorkloadIdentityCredentials

    service_account = settings.claude_gcp_service_account or None
    return WorkloadIdentityCredentials(
        identity_token_provider=token_provider or (lambda: google_id_token(service_account)),
        federation_rule_id=settings.anthropic_federation_rule_id,
        organization_id=settings.anthropic_organization_id,
        service_account_id=settings.anthropic_service_account_id or None,
        workspace_id=settings.anthropic_workspace_id or None,
    )
