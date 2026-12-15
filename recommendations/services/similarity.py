"""
Item-item co-purchase/co-like similarity (stage 2 of the learning pipeline).

Builds a weighted cosine-similarity table (BeerSimilarity) from two signal
sources:
  - Purchase baskets: distinct products a customer has bought (OrderLine,
    synced by services/order_sync.py).
  - Swipe-like baskets: distinct beers a user swiped "like" on
    (SwipeSignal, stage 1).

A purchase is an explicit financial commitment; a swipe-like is free and
far more casual, so it carries half the co-occurrence weight of a purchase.
"""

import logging
import math
from collections import defaultdict
from itertools import combinations

from django.db import transaction

logger = logging.getLogger(__name__)

# Relative trust in each signal type. A purchase basket's co-occurrence
# counts fully; a swipe-like basket counts at half weight — it's a free,
# no-commitment tap, not a purchase decision.
PURCHASE_WEIGHT = 1.0
SWIPE_LIKE_WEIGHT = 0.5

# A purchase basket (one customer's distinct bought products) outside this
# range carries no useful co-purchase signal: a single product produces no
# pair at all, and a huge distinct-product count is wholesale/bot-like
# noise that would otherwise dominate every pair it touches.
MIN_BASKET_SIZE = 2
MAX_BASKET_SIZE = 100

# Raw (unweighted) number of baskets a pair must co-occur in before its
# similarity is trusted — guards against a single shared basket producing a
# spurious high-confidence pair.
MIN_CO_OCCURRENCE = 2

TOP_N = 10


def _purchase_baskets() -> dict:
    """customer_key -> set of distinct shopify_product_id, size-filtered."""
    from recommendations.models import OrderLine

    baskets = defaultdict(set)
    rows = (
        OrderLine.objects.exclude(customer_key="")
        .values_list("customer_key", "shopify_product_id")
    )
    for customer_key, product_id in rows:
        baskets[customer_key].add(product_id)

    return {
        key: products for key, products in baskets.items()
        if MIN_BASKET_SIZE <= len(products) <= MAX_BASKET_SIZE
    }


def _swipe_like_baskets() -> dict:
    """
    user_key -> set of distinct liked shopify_id.

    Deliberately NOT size-filtered the way purchase baskets are: the
    wholesale/bot-noise concern above is specific to purchase patterns, and
    a basket with fewer than 2 items simply contributes no pairs (see
    build_similarity_data), so no explicit lower bound is needed either.
    """
    from recommendations.models import SwipeSignal

    baskets = defaultdict(set)
    rows = (
        SwipeSignal.objects.filter(verdict="like")
        .values_list("user_key", "shopify_id")
    )
    for user_key, shopify_id in rows:
        baskets[user_key].add(shopify_id)
    return baskets


def build_similarity_data():
    """
    Aggregate weighted co-occurrence + per-item totals across all baskets.

    Returns (co_weighted, co_count, totals):
      co_weighted[(a, b)] -> summed basket weight for baskets containing both
                              (a, b always stored with a < b)
      co_count[(a, b)]    -> raw (unweighted) number of baskets containing both
      totals[x]           -> summed basket weight for baskets containing x
    """
    co_weighted = defaultdict(float)
    co_count = defaultdict(int)
    totals = defaultdict(float)

    def _add_basket(products, weight):
        for product_id in products:
            totals[product_id] += weight
        for a, b in combinations(sorted(products), 2):
            co_weighted[(a, b)] += weight
            co_count[(a, b)] += 1

    for products in _purchase_baskets().values():
        _add_basket(products, PURCHASE_WEIGHT)

    for products in _swipe_like_baskets().values():
        _add_basket(products, SWIPE_LIKE_WEIGHT)

    return co_weighted, co_count, totals


def compute_similarity_rows() -> list:
    """
    Build the full BeerSimilarity row set (NOT saved) from the current
    purchase + swipe-like signal.

    sim(a, b) = co_weighted(a, b) / sqrt(totals[a] * totals[b]), computed
    only for pairs clearing MIN_CO_OCCURRENCE (raw, unweighted basket
    count). Keeps the top TOP_N neighbors per product, in both directions
    (a's neighbor list gets b, and b's gets a) and ranked 1..TOP_N.
    """
    from recommendations.models import BeerSimilarity

    co_weighted, co_count, totals = build_similarity_data()

    neighbors = defaultdict(list)  # product_id -> [(score, other_id), ...]

    for (a, b), count in co_count.items():
        if count < MIN_CO_OCCURRENCE:
            continue
        denom = math.sqrt(totals[a] * totals[b])
        if denom <= 0:
            continue
        score = co_weighted[(a, b)] / denom
        neighbors[a].append((score, b))
        neighbors[b].append((score, a))

    rows = []
    for product_id, scored in neighbors.items():
        # Sort by score desc; tie-break on the neighbor id for a
        # deterministic rank order.
        scored.sort(key=lambda item: (-item[0], item[1]))
        for rank, (score, other_id) in enumerate(scored[:TOP_N], start=1):
            rows.append(BeerSimilarity(
                shopify_product_id=product_id,
                similar_product_id=other_id,
                score=score,
                rank=rank,
            ))
    return rows


def refresh_similarity() -> dict:
    """
    Rebuild BeerSimilarity from scratch.

    Computed fully in memory first, then swapped in atomically
    (delete-all + bulk_create inside one transaction) — the table is small
    (products x TOP_N rows), so this is simpler and safer than diffing: it
    guarantees no stale row from a changed co-occurrence graph can survive.
    """
    from recommendations.models import BeerSimilarity

    rows = compute_similarity_rows()

    with transaction.atomic():
        BeerSimilarity.objects.all().delete()
        if rows:
            BeerSimilarity.objects.bulk_create(rows)

    stats = {
        "products_with_neighbors": len({r.shopify_product_id for r in rows}),
        "rows_created": len(rows),
    }
    logger.info("refresh_similarity: %s", stats)
    return stats
