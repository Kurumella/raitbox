"""SigV4 request signing for AgentCore Runtime session endpoints.

A session endpoint authenticates every HTTP request, HTTP/2 stream and
WebSocket handshake with a SigV4 signature for the ``bedrock-agentcore``
service; possession of the URL grants nothing. The caller also needs
``bedrock-agentcore:InvokeAgentRuntimeProxy`` on the runtime and its endpoint.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..core.errors import AuthenticationException
from ..core.types import RequestSigner

SERVICE = "bedrock-agentcore"


def make_signer(credentials: Callable[[], Any], region: str) -> RequestSigner:
    """Return a signer that re-reads ``credentials()`` on every call.

    Re-reading keeps refreshed (assumed-role / SSO) credentials current. The body
    is never signed: per the session-endpoint contract an absent
    ``X-Amz-Content-Sha256`` means "empty payload hash", and the body is
    attached after signing.
    """

    def sign(
        method: str, url: str, headers: dict[str, str] | None = None, has_body: bool = False
    ) -> dict[str, str]:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        creds = credentials()
        if creds is None:
            raise AuthenticationException(
                "No AWS credentials available to sign the session-endpoint request."
            )
        hdrs = dict(headers or {})
        if not has_body:
            # The docs recommend an explicit empty body for body-less requests.
            hdrs.setdefault("Content-Length", "0")
        request = AWSRequest(method=method.upper(), url=url, headers=hdrs)
        SigV4Auth(creds.get_frozen_credentials(), SERVICE, region).add_auth(request)
        return dict(request.headers.items())

    return sign
