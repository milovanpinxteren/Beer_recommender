"""
Shopify order-line sync service (stage 2 of the learning pipeline: order-line
corpus + item-item similarity).

The product catalog sync (services/shopify_sync.py) uses Shopify's GraphQL
Admin API. This module deliberately stays on the REST Admin API instead:
`orders.json` with Link-header pagination and a `created_at_min` cursor is
the simplest shape for a one-shot incremental read, and reusing it avoids
building a GraphQL orders query + cursor dance just to flatten line items.

Management-command only (see management/commands/sync_order_lines.py) — this
must NEVER run inside a web request: a cold backfill walks up to a year of
paid orders (~50 pages at 250/page for ~12k orders/yr), which is fine as a
one-time deploy step but would stall a request/worker.
"""

import hashlib
import logging
from datetime import timedelta
from typing import Generator, Optional

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from recommendations.services.shopify_client import request_with_backoff

logger = logging.getLogger(__name__)

# First-run backfill window when OrderSyncState has never synced before.
LOOKBACK_DAYS = 365
# Re-scan window behind the stored cursor: orders can be marked `paid` a
# little after they're created (late/delayed payment capture), so without
# this overlap a razor-thin cursor could permanently miss them.
OVERLAP_DAYS = 2
PAGE_LIMIT = 250


def hash_customer_id(customer_id) -> str:
    """
    sha256 hexdigest of str(shopify customer id) — the SAME function
    SwipeSignal.customer_key documents, so purchase and swipe behavior can
    later be correlated without ever storing a raw customer id.
    """
    return hashlib.sha256(str(customer_id).encode("utf-8")).hexdigest()


class OrderSyncService:
    """Fetch paid Shopify orders (REST, Link-header paginated) and upsert OrderLine rows."""

    def __init__(self):
        self.domain = settings.SHOPIFY_DOMAIN
        self.access_token = settings.SHOPIFY_ACCESS_TOKEN
        self.api_version = settings.SHOPIFY_API_VERSION
        self.base_url = f"https://{self.domain}/admin/api/{self.api_version}/orders.json"
        self.headers = {
            "Content-Type": "application/json",
            "X-Shopify-Access-Token": self.access_token,
        }

    def fetch_orders(self, created_at_min) -> Generator[dict, None, None]:
        """Yield every paid order since `created_at_min`, REST Link-header paginated."""
        params = {
            "status": "any",
            "financial_status": "paid",
            "limit": PAGE_LIMIT,
            "created_at_min": created_at_min.isoformat(),
        }
        url = self.base_url
        page = 0

        while url:
            page += 1
            response = request_with_backoff(
                "GET", url, headers=self.headers, params=params, timeout=30
            )
            data = response.json()
            orders = data.get("orders", [])
            logger.info("sync_order_lines: fetched page %d (%d orders)", page, len(orders))

            for order in orders:
                yield order

            # The Link header's "next" URL already carries its own cursor
            # query params; subsequent requests use it verbatim.
            url = self._next_page_url(response.headers.get("Link"))
            params = None

    @staticmethod
    def _next_page_url(link_header: Optional[str]) -> Optional[str]:
        """Parse rel="next" out of a Shopify Link header, or None on the last page."""
        if not link_header:
            return None
        for part in link_header.split(","):
            segment = part.strip()
            if 'rel="next"' not in segment:
                continue
            start = segment.find("<")
            end = segment.find(">")
            if start != -1 and end != -1:
                return segment[start + 1:end]
        return None

    def sync(self, since) -> dict:
        """
        Fetch and upsert every paid order since `since`.

        Does NOT touch OrderSyncState's cursor — the caller (run_sync)
        advances it only after this returns cleanly, so a mid-run failure
        never loses the next run's retry window.
        """
        from recommendations.models import OrderLine

        stats = {
            "orders_seen": 0,
            "lines_upserted": 0,
            "lines_skipped_no_product": 0,
            "errors": [],
        }

        for order in self.fetch_orders(since):
            try:
                stats["orders_seen"] += 1
                order_id = str(order["id"])

                customer = order.get("customer") or {}
                customer_id = customer.get("id")
                customer_key = hash_customer_id(customer_id) if customer_id else ""

                ordered_at = parse_datetime(order.get("created_at") or "") or timezone.now()

                for line_item in order.get("line_items", []) or []:
                    product_id = line_item.get("product_id")
                    if not product_id:
                        # Custom/removed-product line items carry no product_id
                        # and have no similarity signal to contribute.
                        stats["lines_skipped_no_product"] += 1
                        continue

                    OrderLine.objects.update_or_create(
                        shopify_order_id=order_id,
                        shopify_product_id=str(product_id),
                        defaults={
                            "customer_key": customer_key,
                            # Last write wins on quantity (re-syncing an order
                            # overwrites rather than accumulates) — summing
                            # would double-count on every re-run.
                            "quantity": line_item.get("quantity") or 1,
                            "ordered_at": ordered_at,
                        },
                    )
                    stats["lines_upserted"] += 1

            except Exception as e:
                msg = f"Error processing order {order.get('id', 'unknown')}: {e}"
                logger.error(msg)
                stats["errors"].append(msg)

        logger.info("sync_order_lines: %s", stats)
        return stats


def run_sync(days: Optional[int] = None) -> dict:
    """
    Entry point for `manage.py sync_order_lines`.

    Cursor: `OrderSyncState.last_synced_at - OVERLAP_DAYS`, or
    `now - LOOKBACK_DAYS` on a brand-new install.

    `--days N` is a SAFETY BOUND, not a replacement for the cursor: the
    actual lookback is `min(cursor_since, now - N days)`, i.e. whichever is
    OLDER wins. In normal nightly operation the cursor is already more
    recent than the bound would require, so the bound is inert and the
    cursor drives everything; it only kicks in if the cursor is missing or
    implausibly fresh (e.g. after an outage), forcing at least N days of
    re-scan. The very first backfill at deploy is run manually with
    `--days 365` to make the one-time full window explicit.
    """
    from recommendations.models import OrderSyncState

    state = OrderSyncState.load()
    run_started_at = timezone.now()

    if state.last_synced_at:
        cursor_since = state.last_synced_at - timedelta(days=OVERLAP_DAYS)
    else:
        cursor_since = run_started_at - timedelta(days=LOOKBACK_DAYS)

    if days is not None:
        safety_since = run_started_at - timedelta(days=days)
        since = min(cursor_since, safety_since)
    else:
        since = cursor_since

    service = OrderSyncService()
    stats = service.sync(since)
    stats["since"] = since.isoformat()

    if not stats["errors"]:
        state.last_synced_at = run_started_at
        state.save(update_fields=["last_synced_at"])
    else:
        logger.warning(
            "sync_order_lines: cursor NOT advanced due to %d error(s)",
            len(stats["errors"]),
        )

    return stats
