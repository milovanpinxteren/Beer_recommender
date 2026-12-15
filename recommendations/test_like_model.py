"""
Tests for stage 3 of the learning pipeline: the global like-model
(services/like_model.py) -- feature building, leave-one-out user-context,
the AUC helper, nightly training + quality gates, the dual-signal purchase
evaluation, and the RecommendationEngine inference component.

All DB-backed; no external I/O, same discipline as test_similarity.py /
test_style_similarity.py.
"""

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from recommendations.models import Beer, ModelSnapshot, OrderLine, SwipeSignal
from recommendations.services import like_model
from recommendations.services.recommendation_engine import RecommendationEngine
from recommendations.tests import make_beer, make_profile_data


def _dummy_norm():
    """Trivial normalization params (mean=0, std=1) for feature-builder unit tests."""
    return {
        "abv": {"mean": 0.0, "std": 1.0},
        "price_log": {"mean": 0.0, "std": 1.0},
        "price_raw": {"mean": 0.0, "std": 1.0},
        "rating": {"mean": 0.0, "std": 1.0},
        "rating_count_log": {"mean": 0.0, "std": 1.0},
    }


def make_tiny_spec(style_vocab=None, country_vocab=None):
    return {
        "style_vocab": style_vocab if style_vocab is not None else ["IPA", "Stout"],
        "country_vocab": country_vocab if country_vocab is not None else ["Belgium", "USA"],
        "norm": _dummy_norm(),
    }


def make_swipe(user_key, shopify_id, verdict="like", customer_key="",
                price=None, source="member", swiped_at=None):
    return SwipeSignal.objects.create(
        user_key=user_key, shopify_id=shopify_id, customer_key=customer_key,
        verdict=verdict, price=price, source=source,
        swiped_at=swiped_at or timezone.now(),
    )


def make_snapshot(**overrides):
    defaults = dict(
        version=1, n_train=500,
        metrics={"auc": 0.8, "accuracy": 0.7, "like_rate": 0.5,
                 "purchase_hit_rate": None, "n_eval_users": 0},
        coefficients={"intercept": 0.0},
        feature_spec=make_tiny_spec(),
        active=True,
    )
    defaults.update(overrides)
    return ModelSnapshot.objects.create(**defaults)


# ---------------------------------------------------------------------------
# Feature builder
# ---------------------------------------------------------------------------

class BeerContentFeatureTests(TestCase):
    def test_placeholder_style_is_unknown_never_other(self):
        spec = make_tiny_spec(style_vocab=["IPA"])
        beer = make_beer(style="Overig", untappd_style="")
        feats = like_model.beer_content_features(beer, spec)
        self.assertEqual(feats.get("style:unknown"), 1.0)
        self.assertNotIn("style:other", feats)

    def test_nonplaceholder_style_outside_vocab_is_other(self):
        spec = make_tiny_spec(style_vocab=["IPA"])
        beer = make_beer(style="Barleywine", untappd_style="")
        feats = like_model.beer_content_features(beer, spec)
        self.assertEqual(feats.get("style:other"), 1.0)
        self.assertNotIn("style:unknown", feats)

    def test_style_in_vocab_gets_its_own_bucket(self):
        spec = make_tiny_spec(style_vocab=["IPA"])
        beer = make_beer(style="IPA")
        feats = like_model.beer_content_features(beer, spec)
        self.assertEqual(feats.get("style:IPA"), 1.0)

    def test_placeholder_country_is_unknown(self):
        spec = make_tiny_spec()
        beer = make_beer(country="")
        feats = like_model.beer_content_features(beer, spec)
        self.assertEqual(feats.get("country:unknown"), 1.0)

    def test_country_outside_vocab_is_other(self):
        spec = make_tiny_spec(country_vocab=["Belgium"])
        beer = make_beer(country="Japan")
        feats = like_model.beer_content_features(beer, spec)
        self.assertEqual(feats.get("country:other"), 1.0)

    def test_missing_abv_sets_flag_and_neutral_z(self):
        spec = make_tiny_spec()
        beer = make_beer(abv=None)
        feats = like_model.beer_content_features(beer, spec)
        self.assertEqual(feats["abv_missing"], 1.0)
        self.assertEqual(feats["abv_z"], 0.0)

    def test_present_abv_clears_missing_flag(self):
        spec = make_tiny_spec()
        beer = make_beer(abv=6.0)
        feats = like_model.beer_content_features(beer, spec)
        self.assertEqual(feats["abv_missing"], 0.0)

    def test_missing_price_sets_flag_and_neutral_z(self):
        spec = make_tiny_spec()
        beer = make_beer(price=None)
        feats = like_model.beer_content_features(beer, spec)
        self.assertEqual(feats["price_missing"], 1.0)
        self.assertEqual(feats["price_log_z"], 0.0)

    def test_missing_rating_sets_flag_and_neutral_z(self):
        spec = make_tiny_spec()
        beer = make_beer(untappd_rating=None)
        feats = like_model.beer_content_features(beer, spec)
        self.assertEqual(feats["rating_missing"], 1.0)
        self.assertEqual(feats["rating_z"], 0.0)

    def test_barrel_aged_flag(self):
        spec = make_tiny_spec()
        aged = make_beer(rijpingsmethode="Bourbon vat")
        not_aged = make_beer(rijpingsmethode="")
        self.assertEqual(like_model.beer_content_features(aged, spec)["barrel_aged"], 1.0)
        self.assertEqual(like_model.beer_content_features(not_aged, spec)["barrel_aged"], 0.0)

    def test_vintage_flag(self):
        spec = make_tiny_spec()
        vintage = make_beer(year=2019)
        no_vintage = make_beer(year=None)
        self.assertEqual(like_model.beer_content_features(vintage, spec)["vintage"], 1.0)
        self.assertEqual(like_model.beer_content_features(no_vintage, spec)["vintage"], 0.0)


# ---------------------------------------------------------------------------
# Leave-one-out user-context (pure functions, no DB)
# ---------------------------------------------------------------------------

class LeaveOneOutTests(TestCase):
    def test_single_like_loo_rate_is_neutral(self):
        """A user's SINGLE like of style X must see a neutral (0.5) rate
        once their own row is excluded -- nothing left to compute a rate from."""
        rows = [{"user_key": "u1", "style": "IPA", "verdict": "like",
                  "price": 5.0, "source": "member"}]
        aggregates = like_model.build_user_aggregates(rows)
        context = like_model.training_row_context(rows[0], beer_price=5.0,
                                                    price_std=1.0, aggregates=aggregates)
        self.assertEqual(context["user_style_like_rate"], 0.5)
        self.assertEqual(context["user_overall_like_rate"], 0.5)
        self.assertEqual(context["user_swipe_count_log"], 0.0)

    def test_loo_excludes_only_the_row_itself(self):
        rows = [
            {"user_key": "u1", "style": "IPA", "verdict": "like", "price": 5.0, "source": "member"},
            {"user_key": "u1", "style": "IPA", "verdict": "like", "price": 6.0, "source": "member"},
        ]
        aggregates = like_model.build_user_aggregates(rows)
        context0 = like_model.training_row_context(rows[0], beer_price=5.0,
                                                     price_std=1.0, aggregates=aggregates)
        # Row 0's bucket should reflect only the OTHER row: 1 like, 0 dislikes.
        self.assertAlmostEqual(context0["user_style_like_rate"], like_model.laplace_rate(1, 0))

    def test_loo_does_not_leak_across_styles(self):
        rows = [
            {"user_key": "u1", "style": "IPA", "verdict": "like", "price": 5.0, "source": "member"},
            {"user_key": "u1", "style": "Stout", "verdict": "dislike", "price": None, "source": "member"},
        ]
        aggregates = like_model.build_user_aggregates(rows)
        context0 = like_model.training_row_context(rows[0], beer_price=5.0,
                                                     price_std=1.0, aggregates=aggregates)
        # The Stout dislike must not affect the IPA row's style rate.
        self.assertAlmostEqual(context0["user_style_like_rate"], like_model.laplace_rate(0, 0))
        # But it DOES affect the overall rate (0 likes, 1 dislike left after LOO).
        self.assertAlmostEqual(context0["user_overall_like_rate"], like_model.laplace_rate(0, 1))

    def test_price_delta_uses_loo_price_history(self):
        rows = [
            {"user_key": "u1", "style": "IPA", "verdict": "like", "price": 10.0, "source": "member"},
            {"user_key": "u1", "style": "IPA", "verdict": "like", "price": 20.0, "source": "member"},
        ]
        aggregates = like_model.build_user_aggregates(rows)
        # Row 0's own price (10.0) must be excluded from its own median base -> just [20.0].
        # A large price_std keeps the ±3*std clip from kicking in, so the
        # raw (10.0 - 20.0) delta is visible, just scaled by price_std.
        context0 = like_model.training_row_context(rows[0], beer_price=10.0,
                                                     price_std=100.0, aggregates=aggregates)
        self.assertEqual(context0["price_delta_missing"], 0.0)
        self.assertAlmostEqual(context0["price_delta_z"], (10.0 - 20.0) / 100.0)

    def test_price_delta_missing_when_no_liked_price_history(self):
        rows = [{"user_key": "u1", "style": "IPA", "verdict": "dislike",
                  "price": None, "source": "member"}]
        aggregates = like_model.build_user_aggregates(rows)
        context = like_model.training_row_context(rows[0], beer_price=10.0,
                                                    price_std=1.0, aggregates=aggregates)
        self.assertEqual(context["price_delta_missing"], 1.0)
        self.assertEqual(context["price_delta_z"], 0.0)


# ---------------------------------------------------------------------------
# AUC
# ---------------------------------------------------------------------------

class AUCTests(TestCase):
    def test_perfect_separation_is_one(self):
        y = [0, 0, 0, 1, 1, 1]
        scores = [0.1, 0.2, 0.3, 0.7, 0.8, 0.9]
        self.assertAlmostEqual(like_model.compute_auc(y, scores), 1.0)

    def test_perfectly_reversed_is_zero(self):
        y = [0, 0, 0, 1, 1, 1]
        scores = [0.9, 0.8, 0.7, 0.3, 0.2, 0.1]
        self.assertAlmostEqual(like_model.compute_auc(y, scores), 0.0)

    def test_all_tied_scores_is_half(self):
        y = [0, 1, 0, 1]
        scores = [0.5, 0.5, 0.5, 0.5]
        self.assertAlmostEqual(like_model.compute_auc(y, scores), 0.5)

    def test_hand_computed_mixed_case(self):
        # positives at 0.3 and 0.9; negatives at 0.2 and 0.6.
        # Correctly-ranked pairs: (0.9>0.6) T, (0.9>0.2) T, (0.3>0.6) F, (0.3>0.2) T -> 3/4
        y = [1, 0, 1, 0]
        scores = [0.9, 0.6, 0.3, 0.2]
        self.assertAlmostEqual(like_model.compute_auc(y, scores), 0.75)

    def test_single_class_is_undefined(self):
        self.assertIsNone(like_model.compute_auc([1, 1, 1], [0.2, 0.5, 0.9]))
        self.assertIsNone(like_model.compute_auc([0, 0], [0.2, 0.5]))


# ---------------------------------------------------------------------------
# Training + quality gates
# ---------------------------------------------------------------------------

def _seed_separable_swipe_data(n_users=40, n_each=10):
    """
    A strongly, trivially separable fixture: every user likes `n_each`
    high-ABV beers and dislikes `n_each` low-ABV beers (same `n_each`
    distinct beers reused across all users -- SwipeSignal's uniqueness is
    per (user, beer), so different users CAN swipe the same beer).
    Produces n_users * 2 * n_each SwipeSignal rows.
    """
    high_beers = [make_beer(abv=18.0 + i, style="IPA", country="Belgium", price=Decimal("9.00"))
                  for i in range(n_each)]
    low_beers = [make_beer(abv=3.0 + i * 0.1, style="IPA", country="Belgium", price=Decimal("9.00"))
                 for i in range(n_each)]

    rows = []
    for u in range(n_users):
        user_key = f"u:{u}"
        for beer in high_beers:
            rows.append(SwipeSignal(user_key=user_key, shopify_id=beer.shopify_id,
                                     verdict="like", source="member", swiped_at=timezone.now()))
        for beer in low_beers:
            rows.append(SwipeSignal(user_key=user_key, shopify_id=beer.shopify_id,
                                     verdict="dislike", source="member", swiped_at=timezone.now()))
    SwipeSignal.objects.bulk_create(rows)
    return high_beers, low_beers


def _seed_unlearnable_swipe_data(n_users=40, n_each=10, rng_seed=123):
    """
    Same shape as _seed_separable_swipe_data but verdicts are assigned by
    an independent coin flip (fixed seed -> fully deterministic), so
    there's nothing real to learn from the content features. Note: a
    PERFECTLY symmetric per-user like/dislike split (e.g. a fixed
    alternating pattern) would actually leak a deterministic signal
    through the leave-one-out context features themselves -- every
    "like" row's own-bucket LOO rate sits on one side of 0.5, every
    "dislike" row's on the other, identically for every user, which a
    linear model happily exploits to AUC ~1.0. An independent random coin
    flip per row avoids that artifact: verdicts (and therefore each
    user's own like/dislike mix) aren't deterministic across users, so
    the LOO leak washes out to near-chance AUC instead.
    """
    beers = [make_beer(abv=10.0 + i, style="IPA", country="Belgium", price=Decimal("9.00"))
              for i in range(n_each * 2)]
    rng = __import__("random").Random(rng_seed)

    rows = []
    for u in range(n_users):
        user_key = f"w:{u}"
        for beer in beers:
            verdict = rng.choice(["like", "dislike"])
            rows.append(SwipeSignal(user_key=user_key, shopify_id=beer.shopify_id,
                                     verdict=verdict, source="member", swiped_at=timezone.now()))
    SwipeSignal.objects.bulk_create(rows)
    return beers


class TrainingDeterminismTests(TestCase):
    def test_same_seed_produces_identical_coefficients(self):
        _seed_separable_swipe_data(n_users=10, n_each=4)
        result1 = like_model.train_like_model(seed=7)
        result2 = like_model.train_like_model(seed=7)
        self.assertEqual(result1["coefficients"], result2["coefficients"])
        self.assertEqual(result1["metrics"], result2["metrics"])
        self.assertEqual(result1["n_train"], result2["n_train"])


class TrainingUserSplitTests(TestCase):
    def test_train_and_eval_users_never_overlap(self):
        _seed_separable_swipe_data(n_users=20, n_each=4)

        # Reach into the split logic the same way train_like_model does,
        # using the real SwipeSignal corpus, to assert the partition itself.
        from recommendations.models import Beer as BeerModel
        swipe_rows = list(SwipeSignal.objects.filter(verdict__in=["like", "dislike"])
                           .values("user_key", "shopify_id", "verdict", "price", "source"))
        beers_by_id = {b.shopify_id: b for b in BeerModel.objects.all()}
        distinct_users = sorted({r["user_key"] for r in swipe_rows if r["shopify_id"] in beers_by_id})

        import random as _random
        shuffled = distinct_users[:]
        _random.Random(like_model.SEED).shuffle(shuffled)
        n_eval = max(1, round(len(shuffled) * like_model.EVAL_FRACTION))
        eval_users = set(shuffled[:n_eval])
        train_users = set(shuffled[n_eval:])

        self.assertTrue(eval_users)
        self.assertTrue(train_users)
        self.assertEqual(eval_users & train_users, set())
        self.assertEqual(eval_users | train_users, set(distinct_users))


class TrainingGateTests(TestCase):
    def test_insufficient_n_train_stays_inactive(self):
        _seed_separable_swipe_data(n_users=3, n_each=4)  # well under MIN_N_TRAIN
        result = like_model.train_like_model(seed=1)

        self.assertTrue(result["trained"])
        self.assertLess(result["n_train"], like_model.MIN_N_TRAIN)
        self.assertFalse(result["active"])

        snapshot = ModelSnapshot.objects.get(version=result["version"])
        self.assertFalse(snapshot.active)
        self.assertIsNotNone(snapshot.metrics)  # still visible for monitoring

    def test_low_auc_with_sufficient_n_stays_inactive(self):
        _seed_unlearnable_swipe_data(n_users=40, n_each=10)
        result = like_model.train_like_model(seed=1)

        self.assertTrue(result["trained"])
        self.assertGreaterEqual(result["n_train"], like_model.MIN_N_TRAIN)
        self.assertIsNotNone(result["metrics"]["auc"])
        self.assertLess(result["metrics"]["auc"], like_model.MIN_AUC)
        self.assertFalse(result["active"])

    def test_strong_signal_activates_and_deactivates_predecessor(self):
        predecessor = make_snapshot(version=1, active=True)
        _seed_separable_swipe_data(n_users=40, n_each=10)

        result = like_model.train_like_model(seed=1)

        self.assertTrue(result["trained"])
        self.assertGreaterEqual(result["n_train"], like_model.MIN_N_TRAIN)
        self.assertIsNotNone(result["metrics"]["auc"])
        self.assertGreaterEqual(result["metrics"]["auc"], like_model.MIN_AUC)
        self.assertTrue(result["active"])

        predecessor.refresh_from_db()
        self.assertFalse(predecessor.active)

        new_snapshot = ModelSnapshot.objects.get(version=result["version"])
        self.assertTrue(new_snapshot.active)
        self.assertEqual(ModelSnapshot.objects.filter(active=True).count(), 1)

    def test_no_signal_rows_skips_training(self):
        result = like_model.train_like_model()
        self.assertFalse(result["trained"])
        self.assertEqual(result["reason"], "no_signal_rows")
        self.assertEqual(ModelSnapshot.objects.count(), 0)

    def test_skip_verdict_rows_are_excluded(self):
        beer = make_beer()
        make_swipe("u1", beer.shopify_id, verdict="skip")
        result = like_model.train_like_model()
        self.assertFalse(result["trained"])
        self.assertEqual(result["reason"], "no_signal_rows")


# ---------------------------------------------------------------------------
# Dual-signal purchase evaluation
# ---------------------------------------------------------------------------

class PurchaseHitRateTests(TestCase):
    def test_obvious_fixture_produces_expected_hit_fraction(self):
        # 5 purchased beers at high ABV, 5 non-purchased at low ABV.
        # A model that weights abv_z positively ranks all 5 purchased
        # ones above all 5 non-purchased ones; top 20% of 10 = top 2,
        # both purchased -> hit fraction = 2/5 = 0.4 for this one user.
        purchased_beers = [make_beer(abv=20.0 + i, style="IPA", country="Belgium")
                            for i in range(5)]
        other_beers = [make_beer(abv=1.0 + i, style="IPA", country="Belgium")
                        for i in range(5)]

        make_swipe("buyer", purchased_beers[0].shopify_id, customer_key="custA")

        for beer in purchased_beers:
            OrderLine.objects.create(
                shopify_order_id="o1", shopify_product_id=beer.shopify_id,
                customer_key="custA", ordered_at=timezone.now(),
            )

        spec = like_model.build_feature_spec()
        coefficients = {"abv_z": 10.0, "intercept": 0.0}
        aggregates = like_model.build_user_aggregates([])  # no swipe history needed

        rate, n_eval_users = like_model.evaluate_purchase_hit_rate(
            {"buyer"}, coefficients, spec, aggregates,
        )

        self.assertEqual(n_eval_users, 1)
        self.assertAlmostEqual(rate, 0.4)

    def test_user_below_orderline_threshold_does_not_qualify(self):
        beer = make_beer()
        make_swipe("thin_buyer", beer.shopify_id, customer_key="custB")
        for i in range(like_model.MIN_ORDERLINES_FOR_PURCHASE_EVAL - 1):
            OrderLine.objects.create(
                shopify_order_id=f"o{i}", shopify_product_id=f"P{i}",
                customer_key="custB", ordered_at=timezone.now(),
            )

        spec = like_model.build_feature_spec()
        rate, n_eval_users = like_model.evaluate_purchase_hit_rate(
            {"thin_buyer"}, {"intercept": 0.0}, spec, like_model.build_user_aggregates([]),
        )
        self.assertIsNone(rate)
        self.assertEqual(n_eval_users, 0)

    def test_no_customer_key_does_not_qualify(self):
        beer = make_beer()
        make_swipe("anon", beer.shopify_id, customer_key="")
        spec = like_model.build_feature_spec()
        rate, n_eval_users = like_model.evaluate_purchase_hit_rate(
            {"anon"}, {"intercept": 0.0}, spec, like_model.build_user_aggregates([]),
        )
        self.assertIsNone(rate)
        self.assertEqual(n_eval_users, 0)

    def test_empty_eval_users_short_circuits(self):
        spec = like_model.build_feature_spec()
        rate, n_eval_users = like_model.evaluate_purchase_hit_rate(
            set(), {"intercept": 0.0}, spec, like_model.build_user_aggregates([]),
        )
        self.assertIsNone(rate)
        self.assertEqual(n_eval_users, 0)


# ---------------------------------------------------------------------------
# Inference (RecommendationEngine._score_model)
# ---------------------------------------------------------------------------

class InferenceTests(TestCase):
    def setUp(self):
        like_model.reset_snapshot_cache()

    def tearDown(self):
        like_model.reset_snapshot_cache()

    def test_no_active_snapshot_scores_zero(self):
        beer = make_beer()
        engine = RecommendationEngine(make_profile_data())
        score, reason = engine._score_model(beer)
        self.assertEqual(score, 0.0)
        self.assertIsNone(reason)

    def test_known_weights_produce_expected_bounded_score(self):
        spec = make_tiny_spec()
        coefficients = {"abv_z": 1.5, "intercept": -0.2}
        make_snapshot(version=5, coefficients=coefficients, feature_spec=spec)

        beer = make_beer(abv=10.0, price=None, untappd_rating=None,
                          style="Overig", untappd_style="", country="")
        engine = RecommendationEngine(make_profile_data())
        score, reason = engine._score_model(beer)

        abv_mean = spec["norm"]["abv"]["mean"]
        abv_std = spec["norm"]["abv"]["std"]
        abv_z = (10.0 - abv_mean) / abv_std
        z = coefficients["intercept"] + coefficients["abv_z"] * abv_z
        expected_score = (like_model.sigmoid(z) - 0.5) * 2 * RecommendationEngine.MODEL_WEIGHT

        self.assertAlmostEqual(score, expected_score, places=6)
        self.assertLessEqual(score, RecommendationEngine.MODEL_WEIGHT)
        self.assertGreaterEqual(score, -RecommendationEngine.MODEL_WEIGHT)
        if score > RecommendationEngine.MODEL_WEIGHT * 0.5:
            self.assertEqual(reason, "Matches your taste profile")
        else:
            self.assertIsNone(reason)

    def test_score_is_bounded_regardless_of_extreme_weights(self):
        spec = make_tiny_spec()
        coefficients = {"abv_z": 1000.0, "intercept": 0.0}
        make_snapshot(version=5, coefficients=coefficients, feature_spec=spec)

        beer = make_beer(abv=50.0)
        engine = RecommendationEngine(make_profile_data())
        score, reason = engine._score_model(beer)

        self.assertLessEqual(score, RecommendationEngine.MODEL_WEIGHT)
        self.assertGreaterEqual(score, -RecommendationEngine.MODEL_WEIGHT)
        self.assertEqual(reason, "Matches your taste profile")

    def test_no_active_snapshot_after_deactivation(self):
        spec = make_tiny_spec()
        snapshot = make_snapshot(version=1, coefficients={"abv_z": 5.0, "intercept": 0.0},
                                  feature_spec=spec)
        beer = make_beer(abv=50.0)
        engine = RecommendationEngine(make_profile_data())
        score, _ = engine._score_model(beer)
        self.assertNotEqual(score, 0.0)

        snapshot.active = False
        snapshot.save()
        like_model.reset_snapshot_cache()

        engine2 = RecommendationEngine(make_profile_data())
        score2, reason2 = engine2._score_model(beer)
        self.assertEqual(score2, 0.0)
        self.assertIsNone(reason2)

    def test_model_component_folds_into_total_score(self):
        spec = make_tiny_spec()
        make_snapshot(version=1, coefficients={"abv_z": 5.0, "intercept": 0.0}, feature_spec=spec)
        beer = make_beer(abv=50.0)

        engine = RecommendationEngine(make_profile_data())
        model_score, _ = engine._score_model(beer)
        total = engine.score_beer(beer).score

        self.assertGreater(model_score, 0)
        # Can't assert exact equality against every other component, but
        # the model's positive contribution must be present in the total.
        self.assertGreaterEqual(total, model_score - 0.01)


class SnapshotCacheTTLTests(TestCase):
    def setUp(self):
        like_model.reset_snapshot_cache()

    def tearDown(self):
        like_model.reset_snapshot_cache()

    def test_cache_avoids_requery_within_ttl(self):
        make_snapshot(version=1)

        with self.assertNumQueries(1):
            like_model.get_active_snapshot_cached()
        with self.assertNumQueries(0):
            like_model.get_active_snapshot_cached()
            like_model.get_active_snapshot_cached()

    def test_cache_requeries_after_ttl_expires(self):
        make_snapshot(version=1)
        like_model.get_active_snapshot_cached()

        like_model._SNAPSHOT_CACHE["loaded_at"] = timezone.now() - timedelta(
            seconds=like_model.SNAPSHOT_CACHE_TTL_SECONDS + 1
        )

        with self.assertNumQueries(1):
            like_model.get_active_snapshot_cached()

    def test_engine_instances_share_the_module_cache(self):
        make_snapshot(version=1)
        like_model.get_active_snapshot_cached()  # warm the cache

        beer = make_beer()
        with self.assertNumQueries(0):
            RecommendationEngine(make_profile_data())._score_model(beer)
            RecommendationEngine(make_profile_data())._score_model(beer)
