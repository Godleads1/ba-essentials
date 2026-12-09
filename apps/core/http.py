"""Shared settings for the app's own outgoing HTTPS calls (Paystack, Flutterwave, Termii), and
the JSON request both payment providers share.

Several providers sit behind Cloudflare, which refuses Python's default
"Python-urllib/x.y" User-Agent (Cloudflare error 1010, HTTP 403). Every
outgoing call sends this name instead, so providers see who is calling.
"""

import json
import urllib.error
import urllib.request

USER_AGENT = "BandaEssentials/1.0 (+https://bandaessentials.com)"

TIMEOUT_SECONDS = 15


def send_json(
    url: str,
    *,
    method: str,
    secret: str,
    payload: dict | None,
    name: str,
    error: type[Exception],
    unavailable: type[Exception],
    retry_codes: frozenset[int] = frozenset(),
):
    """Send a JSON request to a payment provider and return its decoded answer.

    Raises `unavailable` when it is worth trying again later (no connection, 5xx, or a code in
    `retry_codes`) and `error` when the provider refused or answered with something unreadable.
    Checking the answer's own status field is left to the caller.
    """
    if not url.startswith("https://"):
        raise error(f"{name} address must use https.")
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {secret}",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # https checked above
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code >= 500 or exc.code in retry_codes:
            raise unavailable(f"{name} returned {exc.code}.") from exc
        raise error(f"{name} returned {exc.code}.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise unavailable(f"{name} could not be reached.") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise error(f"{name} sent an unreadable answer.") from exc
