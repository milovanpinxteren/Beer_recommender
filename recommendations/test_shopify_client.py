"""
Tests for the shared Shopify HTTP retry helpers (services/shopify_client.py)
that back the GraphQL product/customer sync and the REST order-line sync.

This is exactly the code path that failed in production on 2026-12-16: a
GraphQL THROTTLED response (or a plain HTTP 429/5xx) used to raise straight
out of the nightly `sync_shopify` run, which — chained with `&&` in the old
cron line — meant every downstream step never ran. `time.sleep` is always
mocked; these tests must not actually sleep.
"""

import requests
from unittest.mock import patch, MagicMock

from django.test import TestCase

from recommendations.services.shopify_client import (
    execute_shopify_graphql,
    request_with_backoff,
)


def _graphql_response(status_code=200, json_data=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = json_data or {}
    if status_code >= 400:
        http_error = requests.exceptions.HTTPError(response=response)
        response.raise_for_status.side_effect = http_error
    else:
        response.raise_for_status.return_value = None
    return response


THROTTLED_ERROR = {
    "errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]
}
OTHER_ERROR = {
    "errors": [{"message": "Field doesn't exist", "extensions": {"code": "GRAPHQL_PARSE_ERROR"}}]
}
OK_DATA = {"data": {"products": {"edges": []}}}


@patch("recommendations.services.shopify_client.time.sleep")
class ExecuteShopifyGraphqlTests(TestCase):
    def test_throttled_then_success_retries_once(self, mock_sleep):
        responses = [
            _graphql_response(json_data=THROTTLED_ERROR),
            _graphql_response(json_data=OK_DATA),
        ]
        with patch("recommendations.services.shopify_client.requests.post", side_effect=responses):
            result = execute_shopify_graphql("https://x.test/graphql.json", {}, "query { x }")

        self.assertEqual(result, OK_DATA["data"])
        mock_sleep.assert_called_once()

    def test_non_throttle_graphql_error_raises_immediately(self, mock_sleep):
        response = _graphql_response(json_data=OTHER_ERROR)
        with patch("recommendations.services.shopify_client.requests.post", return_value=response):
            with self.assertRaises(Exception):
                execute_shopify_graphql("https://x.test/graphql.json", {}, "query { x }")

        mock_sleep.assert_not_called()

    def test_retries_exhausted_raises(self, mock_sleep):
        # Always THROTTLED — with max_retries=2, that's 3 attempts total
        # (initial + 2 retries) before giving up.
        response = _graphql_response(json_data=THROTTLED_ERROR)
        with patch("recommendations.services.shopify_client.requests.post", return_value=response):
            with self.assertRaises(Exception):
                execute_shopify_graphql(
                    "https://x.test/graphql.json", {}, "query { x }", max_retries=2
                )

        self.assertEqual(mock_sleep.call_count, 2)

    def test_http_429_then_success_retries(self, mock_sleep):
        responses = [
            _graphql_response(status_code=429),
            _graphql_response(json_data=OK_DATA),
        ]
        with patch("recommendations.services.shopify_client.requests.post", side_effect=responses):
            result = execute_shopify_graphql("https://x.test/graphql.json", {}, "query { x }")

        self.assertEqual(result, OK_DATA["data"])
        mock_sleep.assert_called_once()

    def test_http_500_retries_exhausted_raises(self, mock_sleep):
        response = _graphql_response(status_code=503)
        with patch("recommendations.services.shopify_client.requests.post", return_value=response):
            with self.assertRaises(requests.exceptions.HTTPError):
                execute_shopify_graphql(
                    "https://x.test/graphql.json", {}, "query { x }", max_retries=1
                )

        self.assertEqual(mock_sleep.call_count, 1)

    def test_throttle_status_used_to_compute_wait(self, mock_sleep):
        throttled_with_status = {
            "errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}],
            "extensions": {
                "cost": {
                    "requestedQueryCost": 100,
                    "throttleStatus": {"currentlyAvailable": 20, "restoreRate": 10},
                }
            },
        }
        responses = [
            _graphql_response(json_data=throttled_with_status),
            _graphql_response(json_data=OK_DATA),
        ]
        with patch("recommendations.services.shopify_client.requests.post", side_effect=responses):
            execute_shopify_graphql("https://x.test/graphql.json", {}, "query { x }")

        # deficit = 100 - 20 = 80; restoreRate = 10 -> 8s + 0.5s margin
        mock_sleep.assert_called_once_with(8.5)


@patch("recommendations.services.shopify_client.time.sleep")
class RequestWithBackoffTests(TestCase):
    def test_429_then_success_retries(self, mock_sleep):
        rate_limited = MagicMock(status_code=429)
        ok = MagicMock(status_code=200)
        ok.raise_for_status.return_value = None

        with patch(
            "recommendations.services.shopify_client.requests.request",
            side_effect=[rate_limited, ok],
        ):
            result = request_with_backoff("GET", "https://x.test/orders.json")

        self.assertIs(result, ok)
        mock_sleep.assert_called_once()

    def test_non_retryable_status_raises_without_sleep(self, mock_sleep):
        bad = MagicMock(status_code=404)
        bad.raise_for_status.side_effect = requests.exceptions.HTTPError(response=bad)

        with patch("recommendations.services.shopify_client.requests.request", return_value=bad):
            with self.assertRaises(requests.exceptions.HTTPError):
                request_with_backoff("GET", "https://x.test/orders.json")

        mock_sleep.assert_not_called()

    def test_retries_exhausted_raises(self, mock_sleep):
        bad = MagicMock(status_code=503)
        bad.raise_for_status.side_effect = requests.exceptions.HTTPError(response=bad)

        with patch("recommendations.services.shopify_client.requests.request", return_value=bad):
            with self.assertRaises(requests.exceptions.HTTPError):
                request_with_backoff("GET", "https://x.test/orders.json", max_retries=2)

        self.assertEqual(mock_sleep.call_count, 2)
