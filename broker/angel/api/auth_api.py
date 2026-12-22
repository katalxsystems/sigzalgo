import json
from urllib.parse import urlencode

from utils.config import get_broker_api_key
from utils.httpx_client import get_httpx_client
from utils.logging import get_logger

logger = get_logger(__name__)

PUBLISHER_LOGIN_URL = "https://smartapi.angelone.in/publisher-login/v2/login/"
PROFILE_URL = "https://apiconnect.angelone.in/rest/secure/angelbroking/user/v1/getProfile"


def build_login_url(api_key, redirect_url, state):
    """Angel One's own login page for this SmartAPI app.

    Angel sends the browser back to the redirect URL registered on the app
    with ``auth_token``, ``feed_token`` and the same ``state``.
    ``redirect_url`` is only checked against the registered one.
    """
    query = urlencode({"api_key": api_key, "redirect_url": redirect_url, "state": state})
    return f"{PUBLISHER_LOGIN_URL}?{query}"


def authenticate_redirect(auth_token, feed_token, account_id=None):
    """Accept the session Angel returned from its login page.

    Angel hands back the session itself, not a code to exchange, so nothing
    would fail here if the token were stale or belonged to another app.
    Reading the profile with this account's API key proves it works, and is
    the only place the client code is available in this flow.

    Returns:
        (auth_token, feed_token, client_code, error_message)
    """
    api_key = get_broker_api_key(account_id, broker="angel")
    if not api_key:
        return (
            None,
            None,
            None,
            "Angel API key not configured for this account. Set it in Profile > Accounts.",
        )

    auth_token = (auth_token or "").strip()
    if auth_token.lower().startswith("bearer "):
        auth_token = auth_token[7:].strip()
    if not auth_token:
        return None, None, None, "Angel One login was not completed. Please try again."

    try:
        response = get_httpx_client().get(
            PROFILE_URL,
            headers={
                "Authorization": f"Bearer {auth_token}",
                "Accept": "application/json",
                "X-UserType": "USER",
                "X-SourceID": "WEB",
                "X-ClientLocalIP": "CLIENT_LOCAL_IP",
                "X-ClientPublicIP": "CLIENT_PUBLIC_IP",
                "X-MACAddress": "MAC_ADDRESS",
                "X-PrivateKey": api_key,
            },
            timeout=15,
        )
        body = response.json()
    except Exception:
        logger.exception("Could not verify the Angel One login")
        return None, None, None, "Could not reach Angel One to confirm the login. Please try again."

    profile = body.get("data") if isinstance(body, dict) else None
    if not isinstance(profile, dict) or not profile.get("clientcode"):
        detail = body.get("message") if isinstance(body, dict) else None
        logger.error(f"Angel One refused the session from its login page: {detail}")
        return (
            None,
            None,
            None,
            "Angel One did not accept this login. Check that the API key saved for this "
            "account is the one from your SmartAPI app, then try again.",
        )

    if not feed_token:
        logger.warning("Angel One returned no feed token; live prices will not stream")
    return auth_token, feed_token or None, profile["clientcode"], None


def authenticate_broker(clientcode, broker_pin, totp_code, account_id=None):
    """
    Authenticate with the broker and return the auth token.
    """
    api_key = get_broker_api_key(account_id, broker="angel")
    if not api_key:
        return (
            None,
            None,
            "Angel API key not configured for this account. Set it in Profile > Accounts.",
        )

    try:
        # Get the shared httpx client
        client = get_httpx_client()

        payload = json.dumps({"clientcode": clientcode, "password": broker_pin, "totp": totp_code})
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-UserType": "USER",
            "X-SourceID": "WEB",
            "X-ClientLocalIP": "CLIENT_LOCAL_IP",  # Ensure these are handled or replaced appropriately
            "X-ClientPublicIP": "CLIENT_PUBLIC_IP",
            "X-MACAddress": "MAC_ADDRESS",
            "X-PrivateKey": api_key,
        }

        response = client.post(
            "https://apiconnect.angelone.in/rest/auth/angelbroking/user/v1/loginByPassword",
            headers=headers,
            content=payload,
        )

        # Add status attribute for compatibility with the existing codebase
        response.status = response.status_code

        data = response.text
        data_dict = json.loads(data)

        # A refused login comes back with "data": null plus Angel's own
        # message/errorcode (e.g. AG8004 Invalid API Key, invalid TOTP), so
        # check the type before looking inside it.
        login_data = data_dict.get("data")
        if isinstance(login_data, dict) and login_data.get("jwtToken"):
            # Return both JWT token and feed token if available (None if not)
            return login_data["jwtToken"], login_data.get("feedToken"), None

        message = data_dict.get("message") or "Authentication failed. Please try again."
        errorcode = data_dict.get("errorcode") or data_dict.get("errorCode")
        return None, None, f"{message} ({errorcode})" if errorcode else message
    except Exception as e:
        return None, None, str(e)
