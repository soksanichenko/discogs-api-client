"""Tests for the session cookie, OAuth callback binding and header forwarding."""

import base64
import html
import json
import os
import sys
import time
from pathlib import Path

import itsdangerous
import pytest

os.environ['DISCOGS_SECRET_KEY'] = 'test-secret-key'
os.environ['DISCOGS_CONSUMER_KEY'] = 'ck'
os.environ['DISCOGS_CONSUMER_SECRET'] = 'cs'
sys.path.insert(0, str(Path(__file__).parent.parent / 'sources'))

import proxy  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, text='{}', headers=None):
        self.status_code = status_code
        self.text = text
        self.content = text.encode()
        self.headers = headers or {}

    def json(self):
        return json.loads(self.text)


class FakeAsyncClient:
    """Stands in for httpx.AsyncClient and records the calls it receives."""

    calls: list[dict] = []
    reply = FakeResponse()

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, method, url, headers, params=None, content=None):
        self.calls.append({'method': method, 'url': url, 'headers': dict(headers)})
        return self.reply

    async def post(self, url, headers=None):
        self.calls.append({'method': 'POST', 'url': url, 'headers': dict(headers)})
        return self.reply


@pytest.fixture(autouse=True)
def fake_upstream(monkeypatch):
    FakeAsyncClient.calls = []
    FakeAsyncClient.reply = FakeResponse()
    monkeypatch.setattr(proxy.httpx, 'AsyncClient', FakeAsyncClient)
    proxy._pending_tokens.clear()
    yield
    proxy._pending_tokens.clear()


def session_cookie(data: dict) -> str:
    signer = itsdangerous.TimestampSigner('test-secret-key')
    raw = base64.b64encode(json.dumps(data).encode())
    return f'discogs_session={signer.sign(raw).decode()}'


def test_proxy_does_not_forward_cookie_or_forwarding_headers():
    client = TestClient(proxy.app)
    cookie = session_cookie({'token': 'AT', 'secret': 'ATSECRET'})
    client.get(
        '/releases/1',
        headers={
            'Cookie': cookie,
            'X-Forwarded-For': '203.0.113.7',
            'X-Real-IP': '203.0.113.7',
            'X-Forwarded-Proto': 'https',
            'Accept': 'application/json',
        },
    )
    sent = {k.lower(): v for k, v in FakeAsyncClient.calls[-1]['headers'].items()}
    assert not {'cookie', 'x-forwarded-for', 'x-real-ip', 'x-forwarded-proto'} & set(
        sent
    )
    assert sent['accept'] == 'application/json'
    # the request is still signed with the session's OAuth credentials
    assert sent['authorization'].startswith('OAuth ')
    assert 'ATSECRET' not in json.dumps(sent)


def test_session_cookie_lifetime_is_30_days():
    middleware = next(
        m for m in proxy.app.user_middleware if m.cls.__name__ == 'SessionMiddleware'
    )
    assert middleware.kwargs['max_age'] == 60 * 60 * 24 * 30


def start_flow(client, monkeypatch, token='REQTOKEN'):
    FakeAsyncClient.reply = FakeResponse(
        text=f'oauth_token={token}&oauth_token_secret=REQSECRET'
    )
    resp = client.get('/oauth/start', follow_redirects=False)
    assert resp.status_code in (302, 307)
    assert f'oauth_token={token}' in resp.headers['location']


ACCESS = 'oauth_token=AT&oauth_token_secret=ATSECRET&oauth_username=alice'


def test_callback_succeeds_in_the_browser_that_started_the_flow(monkeypatch):
    client = TestClient(proxy.app)
    start_flow(client, monkeypatch)
    FakeAsyncClient.reply = FakeResponse(text=ACCESS)
    resp = client.get('/oauth/callback?oauth_token=REQTOKEN&oauth_verifier=V')
    assert resp.status_code == 200
    assert client.get('/oauth/status').json()['authorized'] is True


def test_callback_from_another_browser_is_rejected():
    attacker = TestClient(proxy.app)
    start_flow(attacker, None)
    victim = TestClient(proxy.app)
    FakeAsyncClient.reply = FakeResponse(text=ACCESS)
    resp = victim.get('/oauth/callback?oauth_token=REQTOKEN&oauth_verifier=V')
    assert resp.status_code == 400
    assert victim.get('/oauth/status').json()['authorized'] is False


def test_callback_with_a_different_token_than_the_session_is_rejected():
    client = TestClient(proxy.app)
    start_flow(client, None, token='MINE')
    proxy._remember_pending('OTHER', 'OTHERSECRET')
    FakeAsyncClient.reply = FakeResponse(text=ACCESS)
    resp = client.get('/oauth/callback?oauth_token=OTHER&oauth_verifier=V')
    assert resp.status_code == 400
    assert client.get('/oauth/status').json()['authorized'] is False


def test_request_token_is_single_use():
    client = TestClient(proxy.app)
    start_flow(client, None)
    FakeAsyncClient.reply = FakeResponse(text=ACCESS)
    assert (
        client.get('/oauth/callback?oauth_token=REQTOKEN&oauth_verifier=V').status_code
        == 200
    )
    assert (
        client.get('/oauth/callback?oauth_token=REQTOKEN&oauth_verifier=V').status_code
        == 400
    )


def test_pending_tokens_expire(monkeypatch):
    proxy._remember_pending('OLD', 'S')
    now = time.monotonic()
    monkeypatch.setattr(proxy.time, 'monotonic', lambda: now + proxy._PENDING_TTL + 1)
    assert proxy._take_pending('OLD') == ''


def test_pending_tokens_are_capped_and_expired_ones_purged(monkeypatch):
    for i in range(proxy._PENDING_MAX + 50):
        proxy._remember_pending(f't{i}', 's')
    assert len(proxy._pending_tokens) == proxy._PENDING_MAX
    assert 't0' not in proxy._pending_tokens
    assert f't{proxy._PENDING_MAX + 49}' in proxy._pending_tokens
    now = time.monotonic()
    monkeypatch.setattr(proxy.time, 'monotonic', lambda: now + proxy._PENDING_TTL + 1)
    proxy._remember_pending('fresh', 's')
    assert list(proxy._pending_tokens) == ['fresh']


@pytest.mark.parametrize('path', ['/oauth/start'])
def test_upstream_error_text_is_escaped(path):
    payload = '<script>alert(1)</script>'
    FakeAsyncClient.reply = FakeResponse(status_code=500, text=payload)
    resp = TestClient(proxy.app).get(path, follow_redirects=False)
    assert resp.status_code == 502
    assert payload not in resp.text
    assert html.escape(payload) in resp.text


def test_callback_error_text_is_escaped():
    client = TestClient(proxy.app)
    start_flow(client, None)
    payload = '<img src=x onerror=alert(1)>'
    FakeAsyncClient.reply = FakeResponse(status_code=401, text=payload)
    resp = client.get('/oauth/callback?oauth_token=REQTOKEN&oauth_verifier=V')
    assert resp.status_code == 502
    assert payload not in resp.text
    assert html.escape(payload) in resp.text
