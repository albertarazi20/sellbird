"""Gmail stand-ins: API messages, a provider on a scripted transport, and the
sender identity and OAuth settings its tests use."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from sellbird.integrations import gmail


def message(message_id, sender="person@example.test", body="Hello"):
    return {
        "id": message_id,
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": "From", "value": sender}],
            "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()},
        },
    }


def transport_provider(monkeypatch, handler):
    client = httpx.AsyncClient

    # The patch below replaces httpx.AsyncClient for the whole process, so
    # other requests in a heartbeat (the Claude usage check) come here too.
    # Only Gmail's reach the scripted handler, so they can't use up its replies.
    def gmail_only(request):
        if request.url.host != "gmail.googleapis.com":
            return httpx.Response(404, json={})
        return handler(request)

    transport = httpx.MockTransport(gmail_only)
    monkeypatch.setattr(
        gmail.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs)
    )
    config = SimpleNamespace(
        persona=SimpleNamespace(name="Synthetic", email="sender@example.invalid")
    )
    p = gmail.GmailProvider(config, SimpleNamespace())
    p._token = AsyncMock(return_value="synthetic-token")
    p.is_configured = lambda: True
    return p


def sender_config(name="Dana", address="dana@example.com"):
    return SimpleNamespace(
        persona=SimpleNamespace(name=name, email=address),
        channels=SimpleNamespace(email=SimpleNamespace(signature=None)),
    )


class Tokens:
    def __init__(self, data=None):
        self.data = data
        self.saved = []

    def load(self):
        return self.data

    def save(self, data):
        self.saved.append(data)


def gmail_transport(sent):
    def handle(request: httpx.Request):
        if str(request.url) == gmail.TOKEN_URL:
            return httpx.Response(200, json={"access_token": "a", "expires_in": 3600})
        if request.url.path.endswith("/messages/send"):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "m1", "threadId": "t1"})
        if request.url.path.endswith("/messages/m1"):
            return httpx.Response(
                200,
                json={
                    "payload": {"headers": [{"name": "Message-ID", "value": "<m1@mail.example>"}]}
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handle)


def oauth_env():
    return SimpleNamespace(gmail_client_id="id", gmail_client_secret="secret")
