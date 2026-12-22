"""Angel One login goes through Angel's own page and returns a live session."""

import inspect
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from flask import Flask, session

from blueprints import brlogin, cms_broker
from broker.angel.api import auth_api
from utils.url_redaction import redact_url_credentials

ACCOUNT = "alice_angel_1"


@pytest.fixture
def profile(monkeypatch):
    """Stub Angel's getProfile; returns (requests seen, reply to give)."""
    seen = []
    reply = {"json": {"status": True, "data": {"clientcode": "A123"}}}

    def handler(request):
        seen.append(request)
        if "error" in reply:
            raise reply["error"]
        return httpx.Response(200, json=reply["json"])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(auth_api, "get_httpx_client", lambda: client)
    monkeypatch.setattr(auth_api, "get_broker_api_key", lambda *_a, **_k: "KEY")
    yield seen, reply
    client.close()


@pytest.fixture
def visit(monkeypatch, profile):
    """Call /angel/callback and return (kind, payload)."""
    app = Flask(__name__)
    app.secret_key = "test-only"
    app.broker_auth_functions = {"angel_auth": lambda *_a, **_k: (None, None, "unused")}
    monkeypatch.setattr(brlogin, "get_broker_api_key", lambda *_a, **_k: "KEY")
    monkeypatch.setattr(brlogin, "_account_has_broker_credentials", lambda *_a: True)
    monkeypatch.setattr(
        brlogin, "get_broker_redirect_url", lambda: "https://algo.example/zerodha/callback"
    )
    monkeypatch.setattr(
        brlogin, "handle_auth_success", lambda token, account, broker, **kw: ("ok", token, account, kw)
    )
    monkeypatch.setattr(brlogin, "handle_auth_failure", lambda msg, **_k: ("failed", msg))
    callback = inspect.unwrap(brlogin.broker_callback)

    def run(query="", state=None, account=ACCOUNT):
        with app.test_request_context(f"/angel/callback{query}"):
            session["user"] = "alice"
            session["pending_account_id"] = account
            if state:
                session["angel_login"] = {"state": state, "account_id": ACCOUNT}
            return callback("angel"), dict(session)

    return run


def test_connecting_sends_the_browser_to_angel(visit):
    response, sess = visit()
    url = urlparse(response.location)
    query = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://smartapi.angelone.in/publisher-login/v2/login/"
    assert query["api_key"] == ["KEY"]
    assert query["redirect_url"] == ["https://algo.example/angel/callback"]
    assert query["state"] == [sess["angel_login"]["state"]]


def test_the_returned_session_is_verified_and_stored(visit, profile):
    seen, _ = profile
    result, sess = visit("?auth_token=JWT&feed_token=FEED&state=s1", state="s1")
    assert result[:3] == ("ok", "JWT", ACCOUNT)
    assert result[3]["feed_token"] == "FEED" and result[3]["user_id"] == "A123"
    assert seen[0].headers["Authorization"] == "Bearer JWT"
    assert seen[0].headers["X-PrivateKey"] == "KEY"
    assert "angel_login" not in sess  # single use


@pytest.mark.parametrize(
    ("query", "state", "account"),
    [
        ("?auth_token=EVIL&feed_token=F&state=other", "s1", ACCOUNT),
        ("?auth_token=EVIL&feed_token=F", "s1", ACCOUNT),
        ("?auth_token=EVIL&feed_token=F&state=s1", None, ACCOUNT),
        ("?auth_token=EVIL&feed_token=F&state=", None, ACCOUNT),
        ("?auth_token=EVIL&feed_token=F&state=s1", "s1", "another_account"),
    ],
)
def test_a_login_this_browser_did_not_start_is_refused(visit, profile, query, state, account):
    result, _ = visit(query, state=state, account=account)
    assert result[0] == "failed"
    assert profile[0] == []


def test_returning_without_a_token_is_a_failed_login(visit):
    result, _ = visit("?state=s1", state="s1")
    assert result[0] == "failed" and "not completed" in result[1]


def test_a_session_angel_rejects_is_not_stored(profile):
    profile[1]["json"] = {"success": False, "message": "Invalid Token", "data": None}
    token, _feed, _uid, error = auth_api.authenticate_redirect("JWT", "FEED", ACCOUNT)
    assert token is None and "API key" in error


def test_an_unreachable_angel_is_reported(profile):
    profile[1]["error"] = httpx.ConnectTimeout("slow")
    token, _feed, _uid, error = auth_api.authenticate_redirect("JWT", "FEED", ACCOUNT)
    assert token is None and "Could not reach" in error


def test_the_cms_flow(profile):
    callback = "https://signalz.in/broker-callback/angel/"
    url, error = cms_broker.LOGIN_URL_BUILDERS["angel"](ACCOUNT, "KEY", callback, "st")
    assert error is None and parse_qs(urlparse(url).query)["redirect_url"] == [callback]

    app = Flask(__name__)
    app.broker_auth_functions = {"angel_auth": lambda *_a, **_k: None}
    with app.app_context():
        params = {"auth_token": "Bearer JWT", "feed_token": "FEED", "state": "st"}
        assert cms_broker.exchange_callback("angel", ACCOUNT, params, callback) == (
            "JWT", "FEED", "A123", None,
        )
        assert "not completed" in cms_broker.exchange_callback("angel", ACCOUNT, {}, callback)[3]


def test_the_session_in_the_return_url_is_redacted():
    text = redact_url_credentials("/angel/callback?auth_token=SECRET1&feed_token=SECRET2&state=s")
    assert "SECRET" not in text
