"""
Crowd-popularity aggregation for the learning pipeline (stage 1).

Aggregates SwipeSignal rows (ingested from the sibling loyalty app's
"Bierhoppen" feature, see views.SwipeSignalIngestView) into denormalized
Beer.crowd_likes / Beer.crowd_dislikes counters, so recommendation scoring
never has to aggregate swipes per-request (see
recommendation_engine.py:_score_crowd).
"""

import logging

from django.db.models import Count, Q

from recommendations.models import Beer, SwipeSignal

logger = logging.getLogger(__name__)


def refresh_crowd_stats() -> dict:
    """
    Recompute Beer.crowd_likes / Beer.crowd_dislikes from SwipeSignal.

    Skips are excluded from both counts. Beers with no signals at all are
    reset to 0 (covers verdicts that were deleted/changed since the last
    refresh, not just beers that never had any).

    Returns a small stats dict for the management command / logs.
    """
    counts = (
        SwipeSignal.objects
        .values("shopify_id")
        .annotate(
            likes=Count("id", filter=Q(verdict="like")),
            dislikes=Count("id", filter=Q(verdict="dislike")),
        )
    )
    counts_by_id = {row["shopify_id"]: (row["likes"], row["dislikes"]) for row in counts}

    beers = list(Beer.objects.all().only("id", "shopify_id", "crowd_likes", "crowd_dislikes"))

    to_update = []
    for beer in beers:
        likes, dislikes = counts_by_id.get(beer.shopify_id, (0, 0))
        if beer.crowd_likes != likes or beer.crowd_dislikes != dislikes:
            beer.crowd_likes = likes
            beer.crowd_dislikes = dislikes
            to_update.append(beer)

    if to_update:
        Beer.objects.bulk_update(to_update, ["crowd_likes", "crowd_dislikes"])

    stats = {
        "beers_considered": len(beers),
        "beers_updated": len(to_update),
        "shopify_ids_with_signals": len(counts_by_id),
    }
    logger.info("refresh_crowd_stats: %s", stats)
    return stats
