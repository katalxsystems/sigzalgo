"""5paisa: browsers log in on 5paisa's page; unattended PIN/TOTP logins still work."""

import inspect
import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from flask import Flask, session

from blueprints import brlogin, cms_broker
from broker.fivepaisa.api import auth_api
from services import broker_auto_login_service
from utils.url_redaction import redact_url_credentials

ACCOUNT = "alice_fivepaisa_1"
KEY = "USERKEY:::UID:::5P123"


@pytest.fixture
def broker(monkeypatch):
    """Stub 5paisa; returns (requests seen, GetAccessToken reply)."""
    seen = []
    reply = {"body": {"AccessToken": "JWT", "ClientCode": "123", "Message": "Success"}}

    def handler(request):
        seen.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        if "error" in reply:
            raise reply["error"]
        if request.url.path.endswith("TOTPLogin"):
            return httpx.Response(200, json={"body": {"RequestToken": "FROM_TOTP"}})
        return httpx.Response(200, json={"body": reply["body"]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(auth_api, "get_httpx_client", lambda: client)
    monkeypatch.setattr(auth_api, "get_broker_api_key", lambda *_a, **_k: KEY)
    monkeypatch.setattr(auth_api, "get_broker_api_secret", lambda *_a, **_k: "ENC")
    yield seen, reply
    client.close()


@pytest.fixture
def visit(monkeypatch, broker):
    app = Flask(__name__)
    app.secret_key = "test-only"
    app.broker_auth_functions = {"fivepaisa_auth": auth_api.authenticate_broker}
    monkeypatch.setattr(brlogin, "get_broker_api_key", lambda *_a, **_k: KEY)
    monkeypatch.setattr(brlogin, "_account_has_broker_credentials", lambda *_a: True)
    monkeypatch.setattr(
        brlogin, "get_broker_redirect_url", lambda: "https://algo.example/zerodha/callback"
    )
    monkeypatch.setattr(
        brlogin, "handle_auth_success", lambda token, account, broker, **_k: ("ok", token, account)
    )
    monkeypatch.setattr(brlogin, "handle_auth_failure", lambda msg, **_k: ("failed", msg))
    callback = inspect.unwrap(brlogin.broker_callback)

    def run(query="", state=None, account=ACCOUNT, **request_args):
        with app.test_request_context(f"/fivepaisa/callback{query}", **request_args):
            session["user"] = "alice"
            session["pending_account_id"] = account
            if state:
                session["fivepaisa_login"] = {"state": state, "account_id": ACCOUNT}
            return callback("fivepaisa"), dict(session)

    return run


def test_connecting_sends_the_browser_to_5paisa(visit):
    response, sess = visit()
    url = urlparse(response.location)
    assert url.netloc == "dev-openapi.5paisa.com" and url.path == "/WebVendorLogin/VLogin/Index"
    assert parse_qs(url.query) == {
        "VendorKey": ["USERKEY"],
        "ResponseURL": ["https://algo.example/fivepaisa/callback"],
        "State": [sess["fivepaisa_login"]["state"]],
    }


@pytest.mark.parametrize("state_name", ["state", "State"])
def test_the_returned_request_token_is_exchanged(visit, broker, state_name):
    result, sess = visit(f"?RequestToken=RT&{state_name}=s1", state="s1")
    assert result == ("ok", "JWT", ACCOUNT)
    assert broker[0] == [
        (
            "GetAccessToken",
            {
                "head": {"Key": "USERKEY"},
                "body": {"RequestToken": "RT", "EncryKey": "ENC", "UserId": "UID"},
            },
        )
    ]
    assert "fivepaisa_login" not in sess  # single use


@pytest.mark.parametrize(
    ("query", "state", "account"),
    [
        ("?RequestToken=EVIL&state=other", "s1", ACCOUNT),
        ("?RequestToken=EVIL", "s1", ACCOUNT),
        ("?RequestToken=EVIL&state=s1", None, ACCOUNT),
        ("?RequestToken=EVIL&state=", None, ACCOUNT),
        ("?RequestToken=EVIL&state=s1", "s1", "another_account"),
    ],
)
def test_a_login_this_browser_did_not_start_is_refused(visit, broker, query, state, account):
    result, _ = visit(query, state=state, account=account)
    assert result[0] == "failed"
    assert broker[0] == []


def test_failures_are_explained(visit, broker):
    _, reply = broker
    assert "not completed" in visit("?state=s1", state="s1")[0][1]

    reply["body"] = {"AccessToken": "JWT", "ClientCode": "999"}
    assert "different 5paisa account" in visit("?RequestToken=RT&state=s1", state="s1")[0][1]

    reply["body"] = {"AccessToken": "", "Message": "Token Expired."}
    assert "did not accept" in visit("?RequestToken=RT&state=s1", state="s1")[0][1]

    reply["error"] = httpx.ConnectTimeout("slow")
    assert "Could not reach" in visit("?RequestToken=RT&state=s1", state="s1")[0][1]


def test_posting_pin_and_totp_still_logs_in(visit, broker):
    form = {"clientid": "123", "pin": "1111", "totp": "222222"}
    result, _ = visit(method="POST", data=form)
    assert result == ("ok", "JWT", ACCOUNT)
    assert [name for name, _ in broker[0]] == ["TOTPLogin", "GetAccessToken"]


def test_the_daily_auto_login_still_works_without_a_browser(broker):
    login = broker_auto_login_service._TOTP_LOGIN_FUNCS["fivepaisa"]
    assert login("123", "1111", "222222", ACCOUNT) == ("JWT", None, None)
    (first, totp), (second, exchange) = broker[0]
    assert (first, second) == ("TOTPLogin", "GetAccessToken")
    assert totp["body"] == {"Email_ID": "123", "TOTP": "222222", "PIN": "1111"}
    assert exchange["body"] == {"RequestToken": "FROM_TOTP", "EncryKey": "ENC", "UserId": "UID"}


def test_the_cms_flow(broker):
    callback = "https://signalz.in/broker-callback/fivepaisa/"
    url, error = cms_broker.LOGIN_URL_BUILDERS["fivepaisa"](ACCOUNT, KEY, callback, "st")
    assert error is None and parse_qs(urlparse(url).query)["ResponseURL"] == [callback]

    app = Flask(__name__)
    app.broker_auth_functions = {"fivepaisa_auth": lambda *_a, **_k: None}
    with app.app_context():
        params = {"RequestToken": "RT", "state": "st"}
        assert cms_broker.exchange_callback("fivepaisa", ACCOUNT, params, callback) == (
            "JWT", None, None, None,
        )
        assert "not completed" in cms_broker.exchange_callback("fivepaisa", ACCOUNT, {}, callback)[3]


def test_the_request_token_in_the_return_url_is_redacted():
    assert "SECRET" not in redact_url_credentials("/fivepaisa/callback?RequestToken=SECRET&state=s")
