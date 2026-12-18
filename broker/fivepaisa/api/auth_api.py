import json
from urllib.parse import urlencode

import httpx

from utils.config import get_broker_api_key, get_broker_api_secret
from utils.httpx_client import get_httpx_client
from utils.logging import get_logger

logger = get_logger(__name__)

LOGIN_PAGE_URL = "https://dev-openapi.5paisa.com/WebVendorLogin/VLogin/Index"
ACCESS_TOKEN_URL = "https://Openapi.5paisa.com/VendorsAPI/Service1.svc/GetAccessToken"
_HEADERS = {"Content-Type": "application/json", "Accept": "application/json"}


def build_login_url(broker_api_key, redirect_url, state):
    """5paisa's own login page for this account's app.

    5paisa sends the browser back to ``redirect_url`` with ``RequestToken``
    and the same ``state``. VendorKey is the User Key, the first part of the
    stored 'user_key:::user_id:::client_id'.
    """
    vendor_key = (broker_api_key or "").split(":::")[0]
    query = urlencode({"VendorKey": vendor_key, "ResponseURL": redirect_url, "State": state})
    return f"{LOGIN_PAGE_URL}?{query}"


def _request_access_token(api_key, api_secret, user_id, request_token):
    """Exchange a request token, from either login, for 5paisa's reply."""
    response = get_httpx_client().post(
        ACCESS_TOKEN_URL,
        json={
            "head": {"Key": api_key},
            "body": {"RequestToken": request_token, "EncryKey": api_secret, "UserId": user_id},
        },
        headers=_HEADERS,
    )
    response.raise_for_status()
    return response.json()


def _same_client(saved, returned):
    """Whether two client codes match, where either may carry a '5P' prefix."""
    saved, returned = (str(code or "").strip().upper() for code in (saved, returned))
    return saved.endswith(returned) or returned.endswith(saved)


def authenticate_redirect(request_token, account_id=None):
    """Finish a login made on 5paisa's own page.

    Returns:
        (access_token, error_message)
    """
    broker_api_key = get_broker_api_key(account_id, broker="fivepaisa")
    api_secret = get_broker_api_secret(account_id, broker="fivepaisa")
    parts = (broker_api_key or "").split(":::")
    if len(parts) != 3 or not all(parts) or not api_secret:
        return None, (
            "5paisa API details are incomplete for this account. In Profile > Accounts, enter the "
            "API key as User_Key:::User_ID:::Client_ID and the Encryption Key as the secret."
        )
    api_key, user_id, client_id = parts

    request_token = (request_token or "").strip()
    if not request_token:
        return None, "5paisa login was not completed. Please try again."

    try:
        data = _request_access_token(api_key, api_secret, user_id, request_token)
    except Exception:
        logger.exception("Could not exchange the 5paisa request token")
        return None, "Could not reach 5paisa to confirm the login. Please try again."

    body = data.get("body") if isinstance(data, dict) else None
    body = body if isinstance(body, dict) else {}
    access_token = body.get("AccessToken")
    if not access_token:
        logger.error(f"5paisa refused the request token: {body.get('Message')}")
        return None, (
            "5paisa did not accept this login. Please connect again. If it keeps failing, check "
            "the 5paisa API details saved in Profile > Accounts."
        )

    # Every order and quote is sent with the saved client ID, so a session for
    # a different 5paisa customer would connect and then fail on each call.
    # A reply without a client code is accepted.
    if not _same_client(client_id, body.get("ClientCode")):
        logger.error("5paisa login was for a different client code than the saved one")
        return None, (
            "You logged in to a different 5paisa account from the one saved here. Log in with the "
            "client ID saved in Profile > Accounts, or correct the saved one."
        )
    return access_token, None


def authenticate_broker(
    clientcode: str, broker_pin: str, totp_code: str, account_id=None
) -> tuple[str | None, str | None]:
    """
    Authenticate with the broker and return the auth token.

    Args:
        clientcode (str): Client's email ID
        broker_pin (str): Broker PIN
        totp_code (str): TOTP code for authentication

    Returns:
        Tuple[Optional[str], Optional[str]]: (access_token, error_message)
    """
    # Retrieve the BROKER_API_KEY and BROKER_API_SECRET (DB-first, .env fallback)
    broker_api_key = get_broker_api_key(account_id, broker="fivepaisa")
    api_secret = get_broker_api_secret(account_id, broker="fivepaisa")

    if not broker_api_key or not api_secret:
        return None, "BROKER_API_KEY or BROKER_API_SECRET not found in environment variables"

    # Split the string to separate the API key and the client ID
    try:
        api_key, user_id, client_id = broker_api_key.split(":::")
    except ValueError:
        return (
            None,
            "BROKER_API_KEY format is incorrect. Expected format: 'api_key:::user_id:::client_id'",
        )

    try:
        # Step 1: Perform TOTP login
        totp_login_data = {
            "head": {"Key": api_key},
            "body": {"Email_ID": clientcode, "TOTP": totp_code, "PIN": broker_pin},
        }

        # Get the shared httpx client
        client = get_httpx_client()

        totp_response = client.post(
            "https://Openapi.5paisa.com/VendorsAPI/Service1.svc/TOTPLogin",
            json=totp_login_data,
            headers=_HEADERS,
        )
        totp_response.raise_for_status()
        totp_data = totp_response.json()

        request_token = totp_data.get("body", {}).get("RequestToken")
        logger.debug(
            "TOTP login response received; request_token_present=%s",
            bool(request_token),
        )
        logger.debug("Request token received")

        if not request_token:
            error_message = totp_data.get("body", {}).get(
                "Message", "Failed to obtain request token. Please try again."
            )
            return None, f"TOTP Login Error: {error_message}"

        # Step 2: Get access token using the request token
        logger.debug("Sending access token request")
        token_data = _request_access_token(api_key, api_secret, user_id, request_token)

        logger.debug(
            "Access-token response received; access_token_present=%s",
            bool(token_data.get("body", {}).get("AccessToken")),
        )

        if "body" in token_data and "AccessToken" in token_data["body"]:
            return token_data["body"]["AccessToken"], None
        else:
            error_message = token_data.get("body", {}).get(
                "Message", "Failed to obtain access token. Please try again."
            )
            return None, f"Access Token Error: {error_message}"

    except httpx.HTTPStatusError as e:
        return None, f"HTTP error occurred: {e.response.status_code} - {e.response.text}"
    except httpx.RequestError as e:
        return None, f"Request error occurred: {str(e)}"
    except json.JSONDecodeError:
        return None, "Failed to parse JSON response from the server"
    except Exception as e:
        return None, str(e)
