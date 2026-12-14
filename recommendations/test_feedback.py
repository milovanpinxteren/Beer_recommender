"""
Tests for explicit per-user swipe feedback ("Bierhoppen").

Feedback travels INLINE per request; the service stays stateless and stores
nothing. These tests pin down both the scoring component and the API contract
the loyalty app implements against. All external I/O stays mocked.
"""

from decimal import Decimal
from unittest.mock import patch, MagicMock

from django.test import TestCase, override_settings

from recommendations.models import Beer, CachedUserProfile
from recommendations.services.recommendation_engine import RecommendationEngine
from recommendations.services.sixpack_engine import SixpackEngine
from recommendations.tests import make_beer, make_profile_data
from recommendations.test_sixpack import (
    make_beer as make_sixpack_beer,
    stout_lover_profile,
)


class FeedbackNormalizationTests(TestCase):
    """Id coercion and the one resolving query against the Beer table."""

    def setUp(self):
        self.stout = make_beer(title="Midnight Velvet", vendor="Dark Arts",
                               style="Imperial Stout", abv=10.0,
                               untappd_rating=4.3, price=Decimal("9.00"))

    def test_string_and_int_ids_both_resolve(self):
        as_string = RecommendationEngine(
            make_profile_data(), feedback={"liked_ids": [self.stout.shopify_id]})
        as_int = RecommendationEngine(
            make_profile_data(), feedback={"liked_ids": [int(self.stout.shopify_id)]})

        self.assertEqual(as_string.liked_ids, {self.stout.shopify_id})
        self.assertEqual(as_int.liked_ids, {self.stout.shopify_id})
        self.assertEqual(as_int.liked_style_counts, {"Stout": 1})

    def test_unknown_ids_silently_ignored(self):
        engine = RecommendationEngine(
            make_profile_data(),
            feedback={"liked_ids": ["999999999", self.stout.shopify_id],
                      "disliked_ids": ["404404"]},
        )
        self.assertEqual(engine.liked_ids, {self.stout.shopify_id})
        self.assertEqual(engine.disliked_ids, set())

    def test_blank_and_none_entries_dropped(self):
        engine = RecommendationEngine(
            make_profile_data(), feedback={"liked_ids": ["", "  ", None]})
        self.assertEqual(engine.liked_ids, set())
        self.assertEqual(engine.liked_style_counts, {})

    def test_absent_and_empty_feedback_are_equivalent(self):
        for feedback in (None, {}, {"liked_ids": [], "disliked_ids": [],
                                    "skipped_ids": []}):
            engine = RecommendationEngine(make_profile_data(), feedback=feedback)
            self.assertEqual(engine.liked_ids, set())
            self.assertEqual(engine.disliked_ids, set())
            self.assertEqual(engine.liked_style_counts, {})
            self.assertEqual(engine.disliked_style_counts, {})

    def test_skipped_ids_accepted_but_unused(self):
        engine = RecommendationEngine(
            make_profile_data(),
            feedback={"skipped_ids": [self.stout.shopify_id]},
        )
        # Normalized for future use, but no scoring or exclusion effect.
        self.assertEqual(engine.skipped_ids, {self.stout.shopify_id})
        self.assertEqual(engine.liked_style_counts, {})
        self.assertEqual(engine.disliked_style_counts, {})
        self.assertEqual(engine._score_explicit_feedback(self.stout), (0, None))

    def test_resolution_costs_one_query(self):
        with self.assertNumQueries(1):
            RecommendationEngine(
                make_profile_data(),
                feedback={"liked_ids": [self.stout.shopify_id],
                          "disliked_ids": ["999999999"]},
            )

    def test_no_feedback_costs_no_query(self):
        with self.assertNumQueries(0):
            RecommendationEngine(make_profile_data(), feedback={})


class FeedbackScoringTests(TestCase):
    def setUp(self):
        # Three stouts the user can swipe, plus an unswiped stout candidate.
        self.liked_stouts = [
            make_beer(title=f"Liked Stout {i}", vendor="Dark Arts",
                      style="Imperial Stout", abv=10.0, untappd_rating=4.2)
            for i in range(3)
        ]
        self.candidate = make_beer(title="Fresh Stout", vendor="Other Brew",
                                   style="Imperial Stout", abv=10.0,
                                   untappd_rating=4.1)
        self.other_style = make_beer(title="Sunny Fields", vendor="Nobody Brew",
                                     style="Pilsner", abv=4.8,
                                     untappd_rating=3.6)

    def _score(self, beer, feedback=None):
        engine = RecommendationEngine(make_profile_data(), feedback=feedback)
        return engine.score_beer(beer).score

    def test_single_like_boosts_same_style_candidate(self):
        base = self._score(self.candidate)
        boosted = self._score(
            self.candidate,
            {"liked_ids": [self.liked_stouts[0].shopify_id]},
        )
        delta = boosted - base
        self.assertGreater(delta, 0)
        self.assertLessEqual(delta, RecommendationEngine.FEEDBACK_WEIGHT)
        # One like out of a min-denominator of 3 => a third of the weight.
        self.assertAlmostEqual(
            delta, RecommendationEngine.FEEDBACK_WEIGHT / 3, places=1)

    def test_three_likes_reach_the_full_weight(self):
        base = self._score(self.candidate)
        boosted = self._score(
            self.candidate,
            {"liked_ids": [b.shopify_id for b in self.liked_stouts]},
        )
        self.assertAlmostEqual(
            boosted - base, RecommendationEngine.FEEDBACK_WEIGHT, places=1)

    def test_dislike_heavy_style_is_penalized(self):
        base = self._score(self.candidate)
        penalized = self._score(
            self.candidate,
            {"disliked_ids": [b.shopify_id for b in self.liked_stouts]},
        )
        delta = penalized - base
        self.assertLess(delta, 0)
        self.assertGreaterEqual(delta, -RecommendationEngine.FEEDBACK_WEIGHT)
        self.assertAlmostEqual(
            delta, -RecommendationEngine.FEEDBACK_WEIGHT, places=1)

    def test_mixed_signals_cancel_out(self):
        base = self._score(self.candidate)
        mixed = self._score(self.candidate, {
            "liked_ids": [self.liked_stouts[0].shopify_id],
            "disliked_ids": [self.liked_stouts[1].shopify_id],
        })
        self.assertAlmostEqual(mixed, base, places=2)

    def test_other_styles_untouched(self):
        base = self._score(self.other_style)
        with_feedback = self._score(
            self.other_style,
            {"liked_ids": [b.shopify_id for b in self.liked_stouts]},
        )
        self.assertAlmostEqual(with_feedback, base, places=2)

    def test_positive_feedback_adds_a_reason(self):
        engine = RecommendationEngine(
            make_profile_data(),
            feedback={"liked_ids": [self.liked_stouts[0].shopify_id]},
        )
        reasons = engine.score_beer(self.candidate).reasons
        self.assertTrue(any("swiping" in r for r in reasons))

    def test_feedback_ids_count_as_tried_regardless_of_name(self):
        engine = RecommendationEngine(
            make_profile_data(),
            feedback={"liked_ids": [self.liked_stouts[0].shopify_id],
                      "disliked_ids": [self.liked_stouts[1].shopify_id]},
        )
        self.assertEqual(engine._check_if_tried(self.liked_stouts[0]), (True, None))
        self.assertEqual(engine._check_if_tried(self.liked_stouts[1]), (True, None))
        self.assertEqual(engine._check_if_tried(self.candidate), (False, None))


class FeedbackResultShapeTests(TestCase):
    def setUp(self):
        self.liked = make_beer(title="Swiped Right", vendor="Dark Arts",
                               style="Imperial Stout", abv=10.0,
                               untappd_rating=4.5)
        self.disliked = make_beer(title="Swiped Left", vendor="Dark Arts",
                                  style="Imperial Stout", abv=10.0,
                                  untappd_rating=4.6)
        self.neutral = make_beer(title="Untouched", vendor="Other Brew",
                                 style="Imperial Stout", abv=9.0,
                                 untappd_rating=4.4)

    def test_no_feedback_matches_current_behavior(self):
        """Regression guard: absent/empty feedback must not move anything."""
        baseline = RecommendationEngine(
            make_profile_data()).get_recommendations(limit=10)
        for feedback in ({}, {"liked_ids": [], "disliked_ids": [],
                              "skipped_ids": []}):
            result = RecommendationEngine(
                make_profile_data(), feedback=feedback
            ).get_recommendations(limit=10)
            self.assertEqual(
                [(r.beer.title, r.score, r.reasons) for r in result.recommendations],
                [(r.beer.title, r.score, r.reasons) for r in baseline.recommendations],
            )
            self.assertEqual(
                [r.beer.title for r in result.tried_beers],
                [r.beer.title for r in baseline.tried_beers],
            )
            self.assertEqual(
                [r.beer.title for r in result.discovery_picks],
                [r.beer.title for r in baseline.discovery_picks],
            )

    def test_disliked_beer_never_appears_anywhere(self):
        result = RecommendationEngine(
            make_profile_data(),
            feedback={"disliked_ids": [self.disliked.shopify_id]},
        ).get_recommendations(limit=10)

        everywhere = [
            r.beer.title
            for r in result.recommendations + result.tried_beers + result.discovery_picks
        ]
        self.assertNotIn("Swiped Left", everywhere)
        self.assertIn("Untouched", [r.beer.title for r in result.recommendations])

    def test_liked_beer_is_tried_not_recommended(self):
        result = RecommendationEngine(
            make_profile_data(),
            feedback={"liked_ids": [self.liked.shopify_id]},
        ).get_recommendations(limit=10)

        self.assertNotIn("Swiped Right",
                         [r.beer.title for r in result.recommendations])
        self.assertNotIn("Swiped Right",
                         [r.beer.title for r in result.discovery_picks])
        self.assertIn("Swiped Right", [r.beer.title for r in result.tried_beers])


class SixpackFeedbackTests(TestCase):
    def setUp(self):
        for i in range(10):
            make_sixpack_beer(i, "Stout", "Stout - Imperial / Double",
                              9 + i * 0.5, vendor=f"Stout Brewery {i % 5}")
        for i in range(10, 18):
            make_sixpack_beer(i, "Quadrupel", "Belgian Quadrupel",
                              8 + (i - 10) * 0.5,
                              vendor=f"Belgian Brewery {i % 4}")
        for i in range(18, 24):
            make_sixpack_beer(i, "Stout", "Stout - Imperial / Double Pastry",
                              10, vendor=f"Pastry Brewery {i}")
        for i in range(24, 28):
            make_sixpack_beer(i, "Barleywine", "Barleywine - English", 11,
                              vendor=f"BW Brewery {i}")
        for i in range(28, 34):
            make_sixpack_beer(i, "IPA", "IPA - New England / Hazy", 7.5,
                              vendor=f"IPA Brewery {i}", rating=4.3)
        for i in range(34, 38):
            make_sixpack_beer(i, "Lambiek/Geuze", "Lambic - Gueuze", 12,
                              vendor=f"Lambic Brewery {i}", rating=4.4)

    def build(self, feedback=None, **overrides):
        engine = SixpackEngine(stout_lover_profile(), feedback=feedback)
        params = dict(
            budget=60,
            adventurousness="balanced",
            exclude_style_categories=[],
            include_alcohol_free=False,
            max_abv=None,
            locked=[],
            exclude_ids=[],
        )
        params.update(overrides)
        return engine.build_pack(**params)

    def test_pack_unchanged_without_feedback(self):
        result = self.build(feedback={})
        self.assertEqual(len(result["slots"]), 6)

    def test_scoring_component_is_inherited_not_duplicated(self):
        candidate = Beer.objects.get(shopify_id="1018")  # a pastry stout
        plain = SixpackEngine(stout_lover_profile())
        boosted = SixpackEngine(
            stout_lover_profile(),
            feedback={"liked_ids": ["1000", "1001", "1002"]},
        )
        delta = (boosted.score_beer(candidate).score
                 - plain.score_beer(candidate).score)
        self.assertAlmostEqual(
            delta, SixpackEngine.FEEDBACK_WEIGHT, places=1)

    def test_disliked_beers_never_enter_any_pool(self):
        disliked = [str(1000 + i) for i in range(10)]  # all plain stouts
        for _ in range(5):
            result = self.build(feedback={"disliked_ids": disliked})
            picked = {s.beer.shopify_id for s in result["slots"]}
            self.assertFalse(picked & set(disliked))
            self.assertEqual(len(result["slots"]), 6)

    def test_liked_beers_are_treated_as_tried_and_skipped(self):
        liked = ["1000", "1001"]
        for _ in range(5):
            result = self.build(feedback={"liked_ids": liked})
            picked = {s.beer.shopify_id for s in result["slots"]}
            self.assertFalse(picked & set(liked))

    def test_liked_style_adds_structured_reason(self):
        result = self.build(feedback={"liked_ids": ["1000", "1001", "1002"]})
        stout_slots = [s for s in result["slots"]
                       if s.beer.style_category == "Stout"]
        self.assertTrue(stout_slots)
        for slot in stout_slots:
            codes = [r["code"] for r in slot.reasons]
            self.assertIn("matches_your_likes", codes)

    def test_feedback_coexists_with_locked_and_exclude(self):
        first = self.build()
        keep = first["slots"][0]
        others = [s.beer.shopify_id for s in first["slots"][1:]]

        second = self.build(
            feedback={"disliked_ids": ["1034", "1035"], "liked_ids": ["1010"]},
            locked=[{"shopify_id": keep.beer.shopify_id, "role": keep.role}],
            exclude_ids=others,
        )
        picked = [s.beer.shopify_id for s in second["slots"]]
        self.assertEqual(len(second["slots"]), 6)
        self.assertIn(keep.beer.shopify_id, picked)
        for excluded in others:
            self.assertNotIn(excluded, picked)
        self.assertNotIn("1034", picked)
        self.assertNotIn("1035", picked)
        self.assertNotIn("1010", picked)


class FeedbackApiTests(TestCase):
    """Request-level contract for POST /api/recommendations/."""

    def setUp(self):
        self.liked = make_beer(title="Swiped Right", vendor="Dark Arts",
                               style="Imperial Stout", abv=10.0,
                               untappd_rating=4.5)
        self.neutral = make_beer(title="Untouched", vendor="Other Brew",
                                 style="Imperial Stout", abv=9.0,
                                 untappd_rating=4.4)
        CachedUserProfile.objects.create(
            untappd_username="", email="known@customer.nl",
            profile_type="shopify", is_valid=True,
        )

    def _post(self, body):
        with patch("recommendations.services.shopify_customer."
                   "get_or_create_profile_from_email",
                   return_value=make_profile_data(username="known@customer.nl")):
            return self.client.post("/api/recommendations/", body,
                                    content_type="application/json")

    def test_feedback_applied_on_the_synchronous_path(self):
        resp = self._post({
            "email": "known@customer.nl",
            "feedback": {"liked_ids": [self.liked.shopify_id]},
        })
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertNotIn("Swiped Right",
                         [r["beer"]["title"] for r in body["recommendations"]])
        self.assertIn("Swiped Right",
                      [r["beer"]["title"] for r in body["tried_beers"]])

    def test_empty_feedback_object_is_a_no_op(self):
        plain = self._post({"email": "known@customer.nl"}).json()
        empty = self._post({"email": "known@customer.nl", "feedback": {}}).json()
        self.assertEqual(
            [(r["beer"]["title"], r["score"]) for r in empty["recommendations"]],
            [(r["beer"]["title"], r["score"]) for r in plain["recommendations"]],
        )

    def test_int_ids_accepted(self):
        resp = self._post({
            "email": "known@customer.nl",
            "feedback": {"disliked_ids": [int(self.liked.shopify_id)]},
        })
        self.assertEqual(resp.status_code, 200)
        titles = [r["beer"]["title"] for r in resp.json()["recommendations"]]
        self.assertNotIn("Swiped Right", titles)

    def test_unknown_ids_are_ignored_not_rejected(self):
        resp = self._post({
            "email": "known@customer.nl",
            "feedback": {"liked_ids": ["123456789", "987654321"]},
        })
        self.assertEqual(resp.status_code, 200)

    def test_too_many_ids_rejected(self):
        resp = self.client.post(
            "/api/recommendations/",
            {"email": "known@customer.nl",
             "feedback": {"liked_ids": [str(i) for i in range(1001)]}},
            content_type="application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("feedback", resp.json()["detail"])

    def test_exactly_the_limit_is_accepted(self):
        resp = self._post({
            "email": "known@customer.nl",
            "feedback": {"liked_ids": [str(i) for i in range(1000)]},
        })
        self.assertEqual(resp.status_code, 200)

    @patch("recommendations.views.generate_recommendations_email_task")
    def test_feedback_forwarded_to_the_async_task(self, mock_task):
        mock_task.delay.return_value = MagicMock(id="task-fb")
        resp = self.client.post(
            "/api/recommendations/",
            {"email": "cold@customer.nl",
             "feedback": {"liked_ids": ["1", "2"], "disliked_ids": ["3"]}},
            content_type="application/json")
        self.assertEqual(resp.status_code, 202)
        kwargs = mock_task.delay.call_args.kwargs
        self.assertEqual(list(kwargs["feedback"]["liked_ids"]), ["1", "2"])
        self.assertEqual(list(kwargs["feedback"]["disliked_ids"]), ["3"])


@override_settings(RECOMMENDER_API_KEY="")
class SixpackFeedbackApiTests(TestCase):
    """Request-level contract for POST /api/sixpack/."""

    def setUp(self):
        CachedUserProfile.objects.create(
            untappd_username="", email="known@b.nl",
            profile_type="shopify", is_valid=True,
        )

    def test_feedback_reaches_the_sixpack_builder(self):
        with patch("recommendations.services.sixpack_engine."
                   "get_sixpack_for_email") as mock_pack:
            beer = make_beer(title="Pack Beer")
            mock_pack.return_value = {
                "profile_type": "shopify",
                "slots": [{"position": 0, "role": "safe", "locked": False,
                           "beer": beer, "reasons": [{"code": "preferred_style"}]}],
                "pack_value": Decimal("12.50"),
                "budget": Decimal("60.00"),
                "within_budget": True,
            }
            resp = self.client.post(
                "/api/sixpack/",
                {"email": "known@b.nl", "budget": 60,
                 "feedback": {"liked_ids": ["1"], "skipped_ids": ["2"]}},
                content_type="application/json")

        self.assertEqual(resp.status_code, 200)
        params = mock_pack.call_args.args[1]
        self.assertEqual(list(params["feedback"]["liked_ids"]), ["1"])
        self.assertEqual(list(params["feedback"]["skipped_ids"]), ["2"])

    @patch("recommendations.tasks.generate_sixpack_task.delay")
    def test_feedback_forwarded_to_the_async_sixpack_task(self, mock_delay):
        mock_delay.return_value = MagicMock(id="six-fb")
        resp = self.client.post(
            "/api/sixpack/",
            {"email": "cold@b.nl", "budget": 60,
             "feedback": {"disliked_ids": ["9"]}},
            content_type="application/json")
        self.assertEqual(resp.status_code, 202)
        params = mock_delay.call_args.kwargs["params"]
        self.assertEqual(list(params["feedback"]["disliked_ids"]), ["9"])

    def test_too_many_ids_rejected(self):
        resp = self.client.post(
            "/api/sixpack/",
            {"email": "known@b.nl", "budget": 60,
             "feedback": {"skipped_ids": [str(i) for i in range(1001)]}},
            content_type="application/json")
        self.assertEqual(resp.status_code, 400)
