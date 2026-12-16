"""
Shared Shopify HTTP helpers: throttle-aware retry for both the GraphQL
Admin API (shopify_sync.py, shopify_customer.py) and the REST Admin API
(order_sync.py).

Shopify's GraphQL API enforces a leaky-bucket cost budget: a query that
asks for more than is currently available comes back as a 200 response
with `errors: [{"extensions": {"code": "THROTTLED"}}]`, not an HTTP error.
The REST API (and GraphQL, occasionally) instead throttles with a plain
HTTP 429, or returns a transient 5xx. Before this module existed, every
caller let either of those raise straight out of a paginated walk — which
is exactly what killed the nightly `sync_shopify` run (see run_nightly.py)
and, via the `&&` cron chain, every step after it.

Both `execute_shopify_graphql` and `request_with_backoff` retry with the
same exponential ladder (2, 4, 8, 16, 30s), capped at `MAX_RETRIES`
attempts, before giving up and raising. `execute_shopify_graphql`
additionally reads Shopify's own `extensions.cost.throttleStatus` (how
many cost points are left, and how fast they refill) when present, and
waits exactly long enough for the query to afford itself instead of the
fixed ladder — falling back to the ladder when that data is absent.
"""

import logging
import time

import requests

logger = logging.getLogger(__name__)

MAX_RETRIES = 5
BACKOFF_SECONDS = [2, 4, 8, 16, 30]


def _ladder_wait(attempt: int) -> float:
    """Fixed exponential backoff for attempt `attempt` (0-indexed)."""
    return BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]


def _throttle_status_wait(data: dict, attempt: int) -> float:
    """
    Compute how long to sleep from Shopify's `extensions.cost.throttleStatus`
    (currentlyAvailable / restoreRate points-per-second), if present on the
    response. Falls back to the fixed ladder when the extension is missing
    or malformed.
    """
    try:
        throttle_status = data["extensions"]["cost"]["throttleStatus"]
        currently_available = float(throttle_status["currentlyAvailable"])
        restore_rate = float(throttle_status["restoreRate"])
        requested_cost = float(data["extensions"]["cost"]["requestedQueryCost"])
    except (KeyError, TypeError, ValueError):
        return _ladder_wait(attempt)

    if restore_rate <= 0:
        return _ladder_wait(attempt)

    deficit = requested_cost - currently_available
    if deficit <= 0:
        # Shopify says we could afford it already; the THROTTLED response
        # was likely a race against another request draining the bucket.
        # A short fixed wait is safer than a 0s busy-retry.
        return _ladder_wait(attempt)

    # Small safety margin so we don't retry a hair too early.
    return (deficit / restore_rate) + 0.5


def execute_shopify_graphql(
    endpoint: str,
    headers: dict,
    query: str,
    variables: dict = None,
    timeout: int = 30,
    max_retries: int = MAX_RETRIES,
) -> dict:
    """
    POST a GraphQL query to Shopify, retrying on throttling.

    Retries (exponential backoff, `max_retries` attempts) when:
      - the HTTP response is 429 or 5xx (`raise_for_status` trips), or
      - the GraphQL response body carries an error with
        `extensions.code == "THROTTLED"` (Shopify's cost-budget throttle,
        which comes back as a 200 with an error, not an HTTP error).

    Any other GraphQL error raises immediately — it is not a throttle
    situation and retrying would just repeat the same failure.

    Returns `data["data"]` on success, matching the pre-existing
    `_execute_query` return shape in both callers.
    """
    payload = {"query": query}
    if variables:
        payload["variables"] = variables

    attempt = 0
    while True:
        try:
            response = requests.post(endpoint, json=payload, headers=headers, timeout=timeout)
            response.raise_for_status()
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            retryable = status == 429 or (status is not None and 500 <= status < 600)
            if retryable and attempt < max_retries:
                wait = _ladder_wait(attempt)
                logger.warning(
                    "Shopify GraphQL request got HTTP %s, retrying in %.1fs (attempt %d/%d)",
                    status, wait, attempt + 1, max_retries,
                )
                time.sleep(wait)
                attempt += 1
                continue
            raise

        data = response.json()
        if "errors" in data:
            throttled = any(
                (error.get("extensions") or {}).get("code") == "THROTTLED"
                for error in data["errors"]
            )
            if throttled and attempt < max_retries:
                wait = _throttle_status_wait(data, attempt)
                logger.warning(
                    "Shopify GraphQL THROTTLED, retrying in %.1fs (attempt %d/%d)",
                    wait, attempt + 1, max_retries,
                )
                time.sleep(wait)
                attempt += 1
                continue

            logger.error(f"GraphQL errors: {data['errors']}")
            raise Exception(f"GraphQL errors: {data['errors']}")

        return data.get("data", {})


def request_with_backoff(
    method: str,
    url: str,
    max_retries: int = MAX_RETRIES,
    **kwargs,
) -> requests.Response:
    """
    requests.request() wrapper that retries on HTTP 429 / 5xx with the same
    exponential ladder as execute_shopify_graphql, instead of letting
    raise_for_status() abort the caller immediately. Used by the REST Admin
    API order sync (order_sync.py), which has no GraphQL error body to
    inspect, only HTTP status.
    """
    attempt = 0
    while True:
        response = requests.request(method, url, **kwargs)
        retryable = response.status_code == 429 or 500 <= response.status_code < 600
        if retryable and attempt < max_retries:
            wait = _ladder_wait(attempt)
            logger.warning(
                "Shopify REST request got HTTP %s, retrying in %.1fs (attempt %d/%d)",
                response.status_code, wait, attempt + 1, max_retries,
            )
            time.sleep(wait)
            attempt += 1
            continue

        response.raise_for_status()
        return response
