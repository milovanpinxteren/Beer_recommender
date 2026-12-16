"""
Tests for stage 2 of the learning pipeline: the order-line corpus sync
(services/order_sync.py), the item-item co-purchase/co-like similarity
table (services/similarity.py), the resulting scoring component
(RecommendationEngine._score_similar_to_likes), and the similar-beers API.

All external I/O (Shopify REST calls) is mocked — this suite runs offline,
same discipline as test_signals.py.
"""

import hashlib
from datetime import timedelta
from unittest.mock import patch, MagicMock

from django.test import TestCase, override_settings
from django.utils import timezone

from recommendations.models import OrderLine, OrderSyncState, BeerSimilarity, SwipeSignal
from recommendations.services import order_sync
from recommendations.services.order_sync import OrderSyncService, hash_customer_id, run_sync
from recommendations.services.similarity import (
    _purchase_baskets,
    _swipe_like_baskets,
    compute_similarity_rows,
    refresh_similarity,
    PURCHASE_WEIGHT,
    SWIPE_LIKE_WEIGHT,
    MIN_CO_OCCURRENCE,
    MIN_BASKET_SIZE,
    MAX_BASKET_SIZE,
    TOP_N,
)
from recommendations.services.recommendation_engine import RecommendationEngine
from recommendations.tests import make_beer, make_profile_data


def make_order_line(order_id, product_id, customer_key="cust", quantity=1, ordered_at=None):
    return OrderLine.objects.create(
        shopify_order_id=order_id,
        shopify_product_id=product_id,
        customer_key=customer_key,
        quantity=quantity,
        ordered_at=ordered_at or timezone.now(),
    )


def make_swipe_like(user_key, shopify_id):
    return SwipeSignal.objects.create(
        user_key=user_key, shopify_id=shopify_id, verdict="like",
        source="member", swiped_at=timezone.now(),
    )


# ---------------------------------------------------------------------------
# Similarity math
# ---------------------------------------------------------------------------

class PurchaseBasketFilterTests(TestCase):
    """The 2-100 distinct-product basket filter (bot/wholesale noise guard)."""

    def test_single_product_basket_excluded(self):
        make_order_line("o1", "A", customer_key="cust1")
        baskets = _purchase_baskets()
        self.assertNotIn("cust1", baskets)

    def test_basket_in_range_included(self):
        make_order_line("o1", "A", customer_key="cust1")
        make_order_line("o1", "B", customer_key="cust1")
        baskets = _purchase_baskets()
        self.assertEqual(baskets["cust1"], {"A", "B"})

    def test_oversized_basket_excluded(self):
        for i in range(MAX_BASKET_SIZE + 1):
            make_order_line("o1", f"P{i}", customer_key="whale")
        baskets = _purchase_baskets()
        self.assertNotIn("whale", baskets)

    def test_basket_at_max_size_included(self):
        for i in range(MAX_BASKET_SIZE):
            make_order_line("o1", f"P{i}", customer_key="bigcart")
        baskets = _purchase_baskets()
        self.assertIn("bigcart", baskets)
        self.assertEqual(len(baskets["bigcart"]), MAX_BASKET_SIZE)

    def test_blank_customer_key_excluded(self):
        make_order_line("o1", "A", customer_key="")
        make_order_line("o1", "B", customer_key="")
        baskets = _purchase_baskets()
        self.assertEqual(baskets, {})


class SimilarityComputationTests(TestCase):
    def test_co_purchase_produces_symmetric_rows_with_correct_cosine(self):
        # Two customers each buy exactly {A, B}: co_count=2, totals[A]=totals[B]=2.0
        # (two baskets x weight 1.0), co_weighted(A,B)=2.0 -> cosine = 2/sqrt(2*2) = 1.0
        make_order_line("o1", "A", customer_key="cust1")
        make_order_line("o1", "B", customer_key="cust1")
        make_order_line("o2", "A", customer_key="cust2")
        make_order_line("o2", "B", customer_key="cust2")

        rows = compute_similarity_rows()
        by_pair = {(r.shopify_product_id, r.similar_product_id): r for r in rows}

        self.assertIn(("A", "B"), by_pair)
        self.assertIn(("B", "A"), by_pair)
        self.assertAlmostEqual(by_pair[("A", "B")].score, 1.0)
        self.assertAlmostEqual(by_pair[("B", "A")].score, 1.0)
        self.assertEqual(by_pair[("A", "B")].rank, 1)
        self.assertEqual(by_pair[("B", "A")].rank, 1)

    def test_below_min_co_occurrence_produces_no_row(self):
        # Only ONE customer basket contains both A and B -> co_count=1 < MIN_CO_OCCURRENCE.
        self.assertEqual(MIN_CO_OCCURRENCE, 2)
        make_order_line("o1", "A", customer_key="cust1")
        make_order_line("o1", "B", customer_key="cust1")

        rows = compute_similarity_rows()
        pairs = {(r.shopify_product_id, r.similar_product_id) for r in rows}
        self.assertNotIn(("A", "B"), pairs)
        self.assertNotIn(("B", "A"), pairs)

    def test_top_n_cap_and_rank_ordering(self):
        # Product "A" co-occurs (via 2 baskets each) with 15 different
        # products. Each neighbor N_i also appears, via `i` extra 2-item
        # padding baskets, with a distinct filler product — that grows
        # totals[N_i] with i (without touching co_weighted(A, N_i)), so
        # sim(A, N_i) = 2.0 / sqrt(totals[A] * totals[N_i]) shrinks strictly
        # as i increases -> 15 distinct, strictly decreasing scores, and
        # only the top TOP_N should survive, ranked 1..TOP_N best first.
        for i in range(15):
            other = f"N{i}"
            for extra in range(i):
                pad_product = f"PAD-{other}-{extra}"
                make_order_line(f"pad-{other}-{extra}", other, customer_key=f"padder-{other}-{extra}")
                make_order_line(f"pad-{other}-{extra}", pad_product, customer_key=f"padder-{other}-{extra}")
            make_order_line(f"o-{other}-1", "A", customer_key=f"cust-{other}-1")
            make_order_line(f"o-{other}-1", other, customer_key=f"cust-{other}-1")
            make_order_line(f"o-{other}-2", "A", customer_key=f"cust-{other}-2")
            make_order_line(f"o-{other}-2", other, customer_key=f"cust-{other}-2")

        rows = compute_similarity_rows()
        a_rows = sorted([r for r in rows if r.shopify_product_id == "A"], key=lambda r: r.rank)

        self.assertEqual(len(a_rows), TOP_N)
        self.assertEqual([r.rank for r in a_rows], list(range(1, TOP_N + 1)))
        scores = [r.score for r in a_rows]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_swipe_likes_contribute_at_half_weight(self):
        self.assertEqual(SWIPE_LIKE_WEIGHT, 0.5)
        self.assertEqual(PURCHASE_WEIGHT, 1.0)

        # Two users like both C and D (swipe signal only, no purchases).
        make_swipe_like("u:1", "C")
        make_swipe_like("u:1", "D")
        make_swipe_like("u:2", "C")
        make_swipe_like("u:2", "D")

        rows = compute_similarity_rows()
        by_pair = {(r.shopify_product_id, r.similar_product_id): r for r in rows}

        # Pure swipe-only co-occurrence still normalizes to cosine 1.0
        # (co_weighted=1.0, totals=1.0 each, since weight cancels in cosine).
        self.assertIn(("C", "D"), by_pair)
        self.assertAlmostEqual(by_pair[("C", "D")].score, 1.0)

        # Now compare a MIXED pair: purchases outweigh an equal number of
        # swipe-likes because of the weight difference entering totals/co.
        make_order_line("o1", "E", customer_key="cust1")
        make_order_line("o1", "F", customer_key="cust1")
        make_order_line("o2", "E", customer_key="cust2")
        make_order_line("o2", "F", customer_key="cust2")
        # Same co-occurrence shape via swipes only (G, H):
        make_swipe_like("u:3", "G")
        make_swipe_like("u:3", "H")
        make_swipe_like("u:4", "G")
        make_swipe_like("u:4", "H")

        rows = compute_similarity_rows()
        by_pair = {(r.shopify_product_id, r.similar_product_id): r for r in rows}
        # Both are pure same-weight pairs so both normalize to 1.0 cosine —
        # the weight only matters once a product mixes BOTH signal types,
        # which the mixed-signal test below exercises directly.
        self.assertAlmostEqual(by_pair[("E", "F")].score, 1.0)
        self.assertAlmostEqual(by_pair[("G", "H")].score, 1.0)

    def test_mixed_signal_weighting(self):
        """
        Product X: bought alongside Y by one customer (weight 1.0), and
        liked alongside Y by one swiper (weight 0.5). A third pair, Y with
        Z bought by two customers, should score higher than X~Y because
        X~Y's total includes the diluting half-weight swipe contribution.
        """
        make_order_line("o1", "X", customer_key="cust1")
        make_order_line("o1", "Y", customer_key="cust1")
        make_order_line("o2", "X", customer_key="cust2")
        make_order_line("o2", "Y", customer_key="cust2")
        # Add a swipe-like co-occurrence for X with a brand new product W,
        # inflating totals[X] without inflating co_weighted(X, Y).
        make_swipe_like("u:1", "X")
        make_swipe_like("u:1", "W")
        make_swipe_like("u:2", "X")
        make_swipe_like("u:2", "W")

        rows = compute_similarity_rows()
        by_pair = {(r.shopify_product_id, r.similar_product_id): r for r in rows}

        # totals[X] = 2*PURCHASE_WEIGHT + 2*SWIPE_LIKE_WEIGHT = 3.0
        # totals[Y] = 2*PURCHASE_WEIGHT = 2.0
        # co_weighted(X,Y) = 2*PURCHASE_WEIGHT = 2.0
        # sim = 2.0 / sqrt(3.0 * 2.0)
        import math
        expected = 2.0 / math.sqrt(3.0 * 2.0)
        self.assertAlmostEqual(by_pair[("X", "Y")].score, expected)
        self.assertLess(by_pair[("X", "Y")].score, 1.0)


class RefreshSimilarityAtomicityTests(TestCase):
    def test_rebuild_replaces_stale_rows(self):
        # Seed a stale row that no longer matches current signal data.
        BeerSimilarity.objects.create(
            shopify_product_id="stale-a", similar_product_id="stale-b",
            score=0.99, rank=1,
        )
        self.assertEqual(BeerSimilarity.objects.count(), 1)

        # No OrderLine/SwipeSignal data at all -> rebuild wipes everything.
        stats = refresh_similarity()

        self.assertEqual(BeerSimilarity.objects.count(), 0)
        self.assertEqual(stats["rows_created"], 0)

    def test_rebuild_produces_fresh_rows_and_drops_old_ones(self):
        BeerSimilarity.objects.create(
            shopify_product_id="old", similar_product_id="irrelevant",
            score=0.5, rank=1,
        )

        make_order_line("o1", "A", customer_key="cust1")
        make_order_line("o1", "B", customer_key="cust1")
        make_order_line("o2", "A", customer_key="cust2")
        make_order_line("o2", "B", customer_key="cust2")

        stats = refresh_similarity()

        self.assertFalse(BeerSimilarity.objects.filter(shopify_product_id="old").exists())
        self.assertTrue(
            BeerSimilarity.objects.filter(
                shopify_product_id="A", similar_product_id="B"
            ).exists()
        )
        self.assertEqual(stats["rows_created"], 2)  # A->B and B->A
        self.assertEqual(stats["products_with_neighbors"], 2)


# ---------------------------------------------------------------------------
# Scoring component
# ---------------------------------------------------------------------------

class ScoreSimilarToLikesTests(TestCase):
    def setUp(self):
        self.liked = make_beer(title="Liked One")
        self.candidate = make_beer(title="Candidate")
        self.other_candidate = make_beer(title="Other Candidate")

    def test_similar_to_a_like_is_boosted(self):
        BeerSimilarity.objects.create(
            shopify_product_id=self.liked.shopify_id,
            similar_product_id=self.candidate.shopify_id,
            score=0.8, rank=1,
        )
        engine = RecommendationEngine(
            make_profile_data(), feedback={"liked_ids": [self.liked.shopify_id]},
        )
        score, reason = engine._score_similar_to_likes(self.candidate)

        self.assertAlmostEqual(score, 0.8 * RecommendationEngine.SIMILAR_WEIGHT)
        self.assertLessEqual(score, RecommendationEngine.SIMILAR_WEIGHT)
        self.assertEqual(reason, "Similar to beers you liked")

    def test_no_feedback_scores_zero(self):
        BeerSimilarity.objects.create(
            shopify_product_id=self.liked.shopify_id,
            similar_product_id=self.candidate.shopify_id,
            score=0.8, rank=1,
        )
        engine = RecommendationEngine(make_profile_data())
        score, reason = engine._score_similar_to_likes(self.candidate)

        self.assertEqual(score, 0.0)
        self.assertIsNone(reason)

    def test_beer_not_a_neighbor_of_any_like_scores_zero(self):
        BeerSimilarity.objects.create(
            shopify_product_id=self.liked.shopify_id,
            similar_product_id=self.candidate.shopify_id,
            score=0.8, rank=1,
        )
        engine = RecommendationEngine(
            make_profile_data(), feedback={"liked_ids": [self.liked.shopify_id]},
        )
        score, reason = engine._score_similar_to_likes(self.other_candidate)

        self.assertEqual(score, 0.0)
        self.assertIsNone(reason)

    def test_best_score_wins_across_multiple_liked_beers(self):
        liked2 = make_beer(title="Liked Two")
        BeerSimilarity.objects.create(
            shopify_product_id=self.liked.shopify_id,
            similar_product_id=self.candidate.shopify_id,
            score=0.3, rank=1,
        )
        BeerSimilarity.objects.create(
            shopify_product_id=liked2.shopify_id,
            similar_product_id=self.candidate.shopify_id,
            score=0.9, rank=1,
        )
        engine = RecommendationEngine(
            make_profile_data(),
            feedback={"liked_ids": [self.liked.shopify_id, liked2.shopify_id]},
        )
        score, _ = engine._score_similar_to_likes(self.candidate)
        self.assertAlmostEqual(score, 0.9 * RecommendationEngine.SIMILAR_WEIGHT)

    def test_prefetch_costs_at_most_one_query_for_many_beers(self):
        BeerSimilarity.objects.create(
            shopify_product_id=self.liked.shopify_id,
            similar_product_id=self.candidate.shopify_id,
            score=0.8, rank=1,
        )
        candidates = [self.candidate, self.other_candidate, make_beer(title="Third")]

        engine = RecommendationEngine(
            make_profile_data(), feedback={"liked_ids": [self.liked.shopify_id]},
        )
        with self.assertNumQueries(1):
            for beer in candidates:
                engine.score_beer(beer)

    def test_no_liked_ids_costs_no_similarity_query(self):
        engine = RecommendationEngine(make_profile_data())
        with self.assertNumQueries(0):
            engine.score_beer(self.candidate)
            engine.score_beer(self.other_candidate)


# ---------------------------------------------------------------------------
# Order sync
# ---------------------------------------------------------------------------

def _mock_response(orders, link_header=None):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"orders": orders}
    response.headers = {"Link": link_header} if link_header else {}
    response.raise_for_status.return_value = None
    return response


class OrderSyncServiceTests(TestCase):
    def test_hash_customer_id_matches_sha256(self):
        self.assertEqual(
            hash_customer_id(12345),
            hashlib.sha256(b"12345").hexdigest(),
        )
        # Same function regardless of int/str input.
        self.assertEqual(hash_customer_id(12345), hash_customer_id("12345"))

    @patch("recommendations.services.shopify_client.requests.request")
    def test_customer_key_hashed_from_order_customer(self, mock_request):
        order = {
            "id": 1,
            "created_at": "2024-01-01T12:00:00+00:00",
            "customer": {"id": 999},
            "line_items": [{"product_id": 111, "quantity": 2}],
        }
        mock_request.return_value = _mock_response([order])

        service = OrderSyncService()
        stats = service.sync(timezone.now() - timedelta(days=1))

        line = OrderLine.objects.get(shopify_order_id="1", shopify_product_id="111")
        self.assertEqual(line.customer_key, hash_customer_id(999))
        self.assertEqual(line.quantity, 2)
        self.assertEqual(stats["lines_upserted"], 1)

    @patch("recommendations.services.shopify_client.requests.request")
    def test_missing_customer_gives_blank_customer_key(self, mock_request):
        order = {
            "id": 2,
            "created_at": "2024-01-01T12:00:00+00:00",
            "line_items": [{"product_id": 111, "quantity": 1}],
        }
        mock_request.return_value = _mock_response([order])

        service = OrderSyncService()
        service.sync(timezone.now() - timedelta(days=1))

        line = OrderLine.objects.get(shopify_order_id="2", shopify_product_id="111")
        self.assertEqual(line.customer_key, "")

    @patch("recommendations.services.shopify_client.requests.request")
    def test_line_item_without_product_id_skipped(self, mock_request):
        order = {
            "id": 3,
            "created_at": "2024-01-01T12:00:00+00:00",
            "customer": {"id": 1},
            "line_items": [{"quantity": 1}],  # no product_id (e.g. a custom fee line)
        }
        mock_request.return_value = _mock_response([order])

        service = OrderSyncService()
        stats = service.sync(timezone.now() - timedelta(days=1))

        self.assertEqual(stats["lines_skipped_no_product"], 1)
        self.assertEqual(OrderLine.objects.count(), 0)

    @patch("recommendations.services.shopify_client.requests.request")
    def test_upsert_idempotent_on_resync(self, mock_request):
        order = {
            "id": 4,
            "created_at": "2024-01-01T12:00:00+00:00",
            "customer": {"id": 1},
            "line_items": [{"product_id": 222, "quantity": 1}],
        }
        mock_request.return_value = _mock_response([order])

        service = OrderSyncService()
        service.sync(timezone.now() - timedelta(days=1))
        service.sync(timezone.now() - timedelta(days=1))

        self.assertEqual(
            OrderLine.objects.filter(shopify_order_id="4", shopify_product_id="222").count(),
            1,
        )

    @patch("recommendations.services.shopify_client.requests.request")
    def test_link_header_pagination_follows_next(self, mock_request):
        order1 = {
            "id": 10, "created_at": "2024-01-01T12:00:00+00:00",
            "customer": {"id": 1}, "line_items": [{"product_id": 1, "quantity": 1}],
        }
        order2 = {
            "id": 11, "created_at": "2024-01-02T12:00:00+00:00",
            "customer": {"id": 1}, "line_items": [{"product_id": 2, "quantity": 1}],
        }
        page1 = _mock_response([order1], link_header='<https://x.test/page2>; rel="next"')
        page2 = _mock_response([order2])
        mock_request.side_effect = [page1, page2]

        service = OrderSyncService()
        stats = service.sync(timezone.now() - timedelta(days=1))

        self.assertEqual(stats["orders_seen"], 2)
        self.assertEqual(mock_request.call_count, 2)
        self.assertEqual(mock_request.call_args_list[1].args[1], "https://x.test/page2")


class RunSyncCursorTests(TestCase):
    @patch("recommendations.services.order_sync.OrderSyncService.sync")
    def test_cursor_advances_only_on_full_success(self, mock_sync):
        mock_sync.return_value = {
            "orders_seen": 1, "lines_upserted": 1,
            "lines_skipped_no_product": 0, "errors": [],
        }
        before = timezone.now()
        run_sync()
        state = OrderSyncState.load()
        self.assertIsNotNone(state.last_synced_at)
        self.assertGreaterEqual(state.last_synced_at, before)

    @patch("recommendations.services.order_sync.OrderSyncService.sync")
    def test_cursor_not_advanced_on_error(self, mock_sync):
        mock_sync.return_value = {
            "orders_seen": 1, "lines_upserted": 0,
            "lines_skipped_no_product": 0, "errors": ["boom"],
        }
        run_sync()
        state = OrderSyncState.load()
        self.assertIsNone(state.last_synced_at)

    @patch("recommendations.services.order_sync.OrderSyncService.sync")
    def test_first_run_uses_lookback_default(self, mock_sync):
        mock_sync.return_value = {
            "orders_seen": 0, "lines_upserted": 0,
            "lines_skipped_no_product": 0, "errors": [],
        }
        run_sync()
        since_arg = mock_sync.call_args.args[0]
        expected = timezone.now() - timedelta(days=order_sync.LOOKBACK_DAYS)
        self.assertAlmostEqual(since_arg.timestamp(), expected.timestamp(), delta=5)

    @patch("recommendations.services.order_sync.OrderSyncService.sync")
    def test_days_safety_bound_wins_when_cursor_is_fresher(self, mock_sync):
        mock_sync.return_value = {
            "orders_seen": 0, "lines_upserted": 0,
            "lines_skipped_no_product": 0, "errors": [],
        }
        state = OrderSyncState.load()
        state.last_synced_at = timezone.now() - timedelta(hours=1)
        state.save()

        run_sync(days=3)
        since_arg = mock_sync.call_args.args[0]
        expected = timezone.now() - timedelta(days=3)
        self.assertAlmostEqual(since_arg.timestamp(), expected.timestamp(), delta=5)

    @patch("recommendations.services.order_sync.OrderSyncService.sync")
    def test_cursor_wins_when_older_than_days_bound(self, mock_sync):
        mock_sync.return_value = {
            "orders_seen": 0, "lines_upserted": 0,
            "lines_skipped_no_product": 0, "errors": [],
        }
        state = OrderSyncState.load()
        state.last_synced_at = timezone.now() - timedelta(days=10)
        state.save()

        run_sync(days=3)
        since_arg = mock_sync.call_args.args[0]
        expected = state.last_synced_at - timedelta(days=order_sync.OVERLAP_DAYS)
        self.assertAlmostEqual(since_arg.timestamp(), expected.timestamp(), delta=5)


# ---------------------------------------------------------------------------
# Similar-beers API
# ---------------------------------------------------------------------------

@override_settings(RECOMMENDER_API_KEY="sekrit")
class BeerSimilarViewTests(TestCase):
    def setUp(self):
        self.beer = make_beer(title="Main Beer")
        self.neighbor = make_beer(title="Neighbor Beer")
        self.inactive_neighbor = make_beer(title="Gone Beer", is_active=False)
        BeerSimilarity.objects.create(
            shopify_product_id=self.beer.shopify_id,
            similar_product_id=self.neighbor.shopify_id,
            score=0.9, rank=1,
        )
        BeerSimilarity.objects.create(
            shopify_product_id=self.beer.shopify_id,
            similar_product_id=self.inactive_neighbor.shopify_id,
            score=0.5, rank=2,
        )

    def _url(self):
        return f"/api/beers/{self.beer.shopify_id}/similar/"

    @override_settings(RECOMMENDER_API_KEY="")
    def test_unset_key_fails_closed_403(self):
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 403)

    def test_wrong_key_403(self):
        resp = self.client.get(self._url(), HTTP_X_RECOMMENDER_KEY="nope")
        self.assertEqual(resp.status_code, 403)

    def test_missing_key_403(self):
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 403)

    def test_happy_path_returns_active_neighbors_only(self):
        resp = self.client.get(self._url(), HTTP_X_RECOMMENDER_KEY="sekrit")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(len(body["similar"]), 1)
        self.assertEqual(body["similar"][0]["beer"]["shopify_id"], self.neighbor.shopify_id)
        self.assertAlmostEqual(body["similar"][0]["score"], 0.9)

    def test_no_rows_returns_empty_list(self):
        other = make_beer(title="Lonely Beer")
        resp = self.client.get(
            f"/api/beers/{other.shopify_id}/similar/", HTTP_X_RECOMMENDER_KEY="sekrit"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"similar": []})
