"""
Tests for stage 1 of the learning pipeline: swipe-signal ingestion
(POST /api/signals/swipes/) and crowd-popularity aggregation/scoring.

All external I/O is irrelevant here (no Shopify/Untappd calls involved) —
these tests only exercise the DB-backed SwipeSignal model, the ingestion
view, refresh_crowd_stats(), and RecommendationEngine._score_crowd().
"""

from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from io import StringIO

from recommendations.models import SwipeSignal
from recommendations.services.crowd import refresh_crowd_stats
from recommendations.services.recommendation_engine import RecommendationEngine
from recommendations.tests import make_beer, make_profile_data


def iso(dt):
    return dt.isoformat()


class SwipeSignalIngestAuthTests(TestCase):
    """Auth is STRICTER than the legacy fail-open sixpack/sync views."""

    def _body(self):
        return {
            "signals": [{
                "user_key": "u:1",
                "shopify_id": "123",
                "verdict": "like",
                "source": "member",
                "swiped_at": iso(timezone.now()),
            }]
        }

    @override_settings(RECOMMENDER_API_KEY="")
    def test_unset_key_fails_closed_403(self):
        resp = self.client.post(
            "/api/signals/swipes/", self._body(), content_type="application/json")
        self.assertEqual(resp.status_code, 403)

    @override_settings(RECOMMENDER_API_KEY="sekrit")
    def test_wrong_key_403(self):
        resp = self.client.post(
            "/api/signals/swipes/", self._body(), content_type="application/json",
            HTTP_X_RECOMMENDER_KEY="nope")
        self.assertEqual(resp.status_code, 403)

    @override_settings(RECOMMENDER_API_KEY="")
    def test_missing_key_header_fails_closed_403(self):
        # Even with no header at all (not just a mismatching one).
        resp = self.client.post(
            "/api/signals/swipes/", self._body(), content_type="application/json")
        self.assertEqual(resp.status_code, 403)

    @override_settings(RECOMMENDER_API_KEY="sekrit")
    def test_correct_key_200(self):
        resp = self.client.post(
            "/api/signals/swipes/", self._body(), content_type="application/json",
            HTTP_X_RECOMMENDER_KEY="sekrit")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["received"], 1)
        self.assertEqual(body["created"], 1)
        self.assertEqual(body["updated"], 0)
        self.assertEqual(body["skipped"], 0)
        self.assertTrue(SwipeSignal.objects.filter(user_key="u:1", shopify_id="123").exists())


@override_settings(RECOMMENDER_API_KEY="sekrit")
class SwipeSignalIngestUpsertTests(TestCase):
    def _post(self, signals):
        return self.client.post(
            "/api/signals/swipes/", {"signals": signals}, content_type="application/json",
            HTTP_X_RECOMMENDER_KEY="sekrit")

    def test_create_then_update(self):
        t0 = timezone.now()
        resp = self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "like",
            "source": "member", "swiped_at": iso(t0),
        }])
        self.assertEqual(resp.json(), {"received": 1, "created": 1, "updated": 0, "skipped": 0})

        t1 = t0 + timedelta(minutes=5)
        resp = self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "dislike",
            "source": "member", "swiped_at": iso(t1),
        }])
        self.assertEqual(resp.json(), {"received": 1, "created": 0, "updated": 1, "skipped": 0})

        row = SwipeSignal.objects.get(user_key="u:1", shopify_id="123")
        self.assertEqual(row.verdict, "dislike")

    def test_out_of_order_replay_does_not_regress_newer_verdict(self):
        t0 = timezone.now()
        t_newer = t0 + timedelta(minutes=10)
        t_older = t0 - timedelta(minutes=10)

        self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "like",
            "source": "member", "swiped_at": iso(t_newer),
        }])

        # A replayed/out-of-order batch carrying an OLDER verdict must not
        # overwrite the newer one.
        resp = self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "dislike",
            "source": "member", "swiped_at": iso(t_older),
        }])
        self.assertEqual(resp.json(), {"received": 1, "created": 0, "updated": 0, "skipped": 1})

        row = SwipeSignal.objects.get(user_key="u:1", shopify_id="123")
        self.assertEqual(row.verdict, "like")

    def test_equal_timestamp_counts_as_update_not_skip(self):
        t0 = timezone.now()
        self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "like",
            "source": "member", "swiped_at": iso(t0),
        }])
        resp = self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "dislike",
            "source": "member", "swiped_at": iso(t0),
        }])
        self.assertEqual(resp.json()["updated"], 1)
        self.assertEqual(resp.json()["skipped"], 0)

    def test_different_users_both_created(self):
        t0 = timezone.now()
        resp = self._post([
            {"user_key": "u:1", "shopify_id": "123", "verdict": "like",
             "source": "member", "swiped_at": iso(t0)},
            {"user_key": "u:2", "shopify_id": "123", "verdict": "dislike",
             "source": "member", "swiped_at": iso(t0)},
        ])
        self.assertEqual(resp.json(), {"received": 2, "created": 2, "updated": 0, "skipped": 0})

    def test_customer_key_and_price_stored(self):
        t0 = timezone.now()
        self._post([{
            "user_key": "u:1", "shopify_id": "123", "customer_key": "abc123",
            "verdict": "like", "price": "8.50", "source": "member", "swiped_at": iso(t0),
        }])
        row = SwipeSignal.objects.get(user_key="u:1", shopify_id="123")
        self.assertEqual(row.customer_key, "abc123")
        self.assertEqual(str(row.price), "8.50")

    def test_guest_source_defaults_blank_customer_key(self):
        t0 = timezone.now()
        self._post([{
            "user_key": "g:session1", "shopify_id": "123",
            "verdict": "skip", "source": "guest", "swiped_at": iso(t0),
        }])
        row = SwipeSignal.objects.get(user_key="g:session1", shopify_id="123")
        self.assertEqual(row.customer_key, "")

    def test_boosted_true_stored(self):
        t0 = timezone.now()
        self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "like",
            "source": "member", "swiped_at": iso(t0), "boosted": True,
        }])
        row = SwipeSignal.objects.get(user_key="u:1", shopify_id="123")
        self.assertTrue(row.boosted)

    def test_boosted_absent_defaults_false(self):
        t0 = timezone.now()
        self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "like",
            "source": "member", "swiped_at": iso(t0),
        }])
        row = SwipeSignal.objects.get(user_key="u:1", shopify_id="123")
        self.assertFalse(row.boosted)

    def test_boosted_null_defaults_false(self):
        t0 = timezone.now()
        self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "like",
            "source": "member", "swiped_at": iso(t0), "boosted": None,
        }])
        row = SwipeSignal.objects.get(user_key="u:1", shopify_id="123")
        self.assertFalse(row.boosted)

    def test_boosted_flips_on_upsert(self):
        t0 = timezone.now()
        self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "like",
            "source": "member", "swiped_at": iso(t0), "boosted": False,
        }])
        row = SwipeSignal.objects.get(user_key="u:1", shopify_id="123")
        self.assertFalse(row.boosted)

        t1 = t0 + timedelta(minutes=5)
        self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "like",
            "source": "member", "swiped_at": iso(t1), "boosted": True,
        }])
        row.refresh_from_db()
        self.assertTrue(row.boosted)

    def test_unknown_extra_key_in_signal_is_tolerated(self):
        t0 = timezone.now()
        resp = self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "like",
            "source": "member", "swiped_at": iso(t0),
            "some_future_field": "whatever",
        }])
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(SwipeSignal.objects.filter(user_key="u:1", shopify_id="123").exists())

    def test_batch_over_limit_rejected_400(self):
        t0 = iso(timezone.now())
        signals = [
            {"user_key": "u:1", "shopify_id": str(i), "verdict": "like",
             "source": "member", "swiped_at": t0}
            for i in range(1001)
        ]
        resp = self._post(signals)
        self.assertEqual(resp.status_code, 400)

    def test_batch_at_limit_accepted(self):
        t0 = iso(timezone.now())
        signals = [
            {"user_key": "u:1", "shopify_id": str(i), "verdict": "like",
             "source": "member", "swiped_at": t0}
            for i in range(1000)
        ]
        resp = self._post(signals)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["created"], 1000)

    def test_invalid_verdict_400(self):
        resp = self._post([{
            "user_key": "u:1", "shopify_id": "123", "verdict": "love",
            "source": "member", "swiped_at": iso(timezone.now()),
        }])
        self.assertEqual(resp.status_code, 400)

    def test_missing_required_field_400(self):
        resp = self._post([{"user_key": "u:1", "shopify_id": "123"}])
        self.assertEqual(resp.status_code, 400)


class RefreshCrowdStatsTests(TestCase):
    def setUp(self):
        self.beer = make_beer(shopify_id="123")
        self.other = make_beer(shopify_id="456")

    def _signal(self, shopify_id, verdict, user_key):
        SwipeSignal.objects.create(
            user_key=user_key, shopify_id=shopify_id, verdict=verdict,
            source="member", swiped_at=timezone.now(),
        )

    def test_counts_correct_and_skips_excluded(self):
        self._signal("123", "like", "u:1")
        self._signal("123", "like", "u:2")
        self._signal("123", "dislike", "u:3")
        self._signal("123", "skip", "u:4")  # must not count anywhere

        refresh_crowd_stats()
        self.beer.refresh_from_db()
        self.assertEqual(self.beer.crowd_likes, 2)
        self.assertEqual(self.beer.crowd_dislikes, 1)

    def test_beers_without_signals_stay_zero(self):
        self._signal("123", "like", "u:1")
        refresh_crowd_stats()
        self.other.refresh_from_db()
        self.assertEqual(self.other.crowd_likes, 0)
        self.assertEqual(self.other.crowd_dislikes, 0)

    def test_stale_counts_reset_to_zero_when_signals_disappear(self):
        self._signal("123", "like", "u:1")
        refresh_crowd_stats()
        self.beer.refresh_from_db()
        self.assertEqual(self.beer.crowd_likes, 1)

        SwipeSignal.objects.all().delete()
        refresh_crowd_stats()
        self.beer.refresh_from_db()
        self.assertEqual(self.beer.crowd_likes, 0)
        self.assertEqual(self.beer.crowd_dislikes, 0)

    def test_management_command_reports_stats(self):
        self._signal("123", "like", "u:1")
        out = StringIO()
        call_command("refresh_crowd_stats", stdout=out)
        self.assertIn("Crowd stats refreshed", out.getvalue())
        self.beer.refresh_from_db()
        self.assertEqual(self.beer.crowd_likes, 1)


class ScoreCrowdTests(TestCase):
    def test_below_min_obs_contributes_zero(self):
        beer = make_beer(crowd_likes=2, crowd_dislikes=0)  # obs=2 < CROWD_MIN_OBS=3
        engine = RecommendationEngine(make_profile_data())
        score, reason = engine._score_crowd(beer)
        self.assertEqual(score, 0.0)
        self.assertIsNone(reason)

    def test_no_signals_contributes_zero(self):
        beer = make_beer(crowd_likes=0, crowd_dislikes=0)
        engine = RecommendationEngine(make_profile_data())
        score, reason = engine._score_crowd(beer)
        self.assertEqual(score, 0.0)

    def test_well_liked_beer_scores_positive(self):
        beer = make_beer(crowd_likes=20, crowd_dislikes=1)
        engine = RecommendationEngine(make_profile_data())
        score, reason = engine._score_crowd(beer)
        self.assertGreater(score, 0)
        self.assertEqual(reason, "Popular with other swipers")

    def test_disliked_beer_scores_negative(self):
        beer = make_beer(crowd_likes=1, crowd_dislikes=20)
        engine = RecommendationEngine(make_profile_data())
        score, reason = engine._score_crowd(beer)
        self.assertLess(score, 0)
        self.assertIsNone(reason)

    def test_bounded_by_crowd_weight(self):
        beer = make_beer(crowd_likes=100000, crowd_dislikes=0)
        engine = RecommendationEngine(make_profile_data())
        score, _ = engine._score_crowd(beer)
        self.assertLessEqual(score, RecommendationEngine.CROWD_WEIGHT)

        beer2 = make_beer(crowd_likes=0, crowd_dislikes=100000)
        score2, _ = engine._score_crowd(beer2)
        self.assertGreaterEqual(score2, -RecommendationEngine.CROWD_WEIGHT)

    def test_score_beer_total_stays_finite_with_crowd_component(self):
        beer = make_beer(
            title="Popular Pick", vendor="Dark Arts", style="Imperial Stout",
            abv=10.0, untappd_rating=4.3, crowd_likes=50, crowd_dislikes=2,
        )
        engine = RecommendationEngine(make_profile_data())
        result = engine.score_beer(beer)
        self.assertTrue(-1000 < result.score < 1000)
        self.assertIsInstance(result.score, float)
