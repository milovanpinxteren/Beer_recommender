"""
Tests for stage 2.5 of the learning pipeline: the style-level similarity
matrix (services/style_similarity.py), the placeholder/taxonomy helpers it
depends on (services/taxonomy.py), the affinity-smoothing scoring
component it feeds (RecommendationEngine._score_style_smoothing), and the
sixpack adjacent-pool preference (SixpackEngine._style_similarity_adjacent).

All DB-backed; no external I/O, same discipline as test_similarity.py.
"""

from decimal import Decimal

from django.test import TestCase

from recommendations.models import Beer, StyleSimilarity
from recommendations.services.taxonomy import (
    PLACEHOLDER_VALUES,
    is_placeholder,
    parse_untappd_family,
    effective_style,
)
from recommendations.services.style_similarity import (
    compute_style_profiles,
    compute_style_similarity_rows,
    refresh_style_similarity,
    MIN_BEERS_PER_STYLE,
    SIMILARITY_THRESHOLD,
    FAMILY_MATCH_CEILING,
    TOP_N,
)
from recommendations.services.recommendation_engine import RecommendationEngine
from recommendations.services.sixpack_engine import SixpackEngine
from recommendations.tests import make_beer, make_profile_data


def make_style_beer(style, untappd_style="", abv=None, price=None,
                     rijpingsmethode="", is_active=True, **overrides):
    """Minimal Beer fixture focused on the fields style_similarity profiles."""
    defaults = {
        "shopify_id": str(make_style_beer._next_id),
        "handle": "style-beer",
        "title": f"Style Beer {make_style_beer._next_id}",
        "vendor": "Test Brewery",
        "style": style,
        "untappd_style": untappd_style,
        "abv": abv,
        "price": Decimal(str(price)) if price is not None else None,
        "rijpingsmethode": rijpingsmethode,
        "is_active": is_active,
        "in_stock": True,
    }
    defaults.update(overrides)
    make_style_beer._next_id += 1
    return Beer.objects.create(**defaults)


make_style_beer._next_id = 5000


def make_group(style, count, untappd_style="", abv=8.0, price=10.0,
               barrel_fraction=0.0, is_active=True):
    """`count` beers sharing a style, with `barrel_fraction` of them barrel-aged."""
    beers = []
    for i in range(count):
        rijpingsmethode = "Bourbon vat" if i < round(count * barrel_fraction) else ""
        beers.append(make_style_beer(
            style=style, untappd_style=untappd_style, abv=abv, price=price,
            rijpingsmethode=rijpingsmethode, is_active=is_active,
        ))
    return beers


# ---------------------------------------------------------------------------
# Taxonomy helpers
# ---------------------------------------------------------------------------

class TaxonomyTests(TestCase):
    def test_placeholder_values_are_lowercase_and_blank(self):
        self.assertEqual(PLACEHOLDER_VALUES, {"", "overig", "onbekend"})

    def test_is_placeholder_case_insensitive(self):
        self.assertTrue(is_placeholder("Overig"))
        self.assertTrue(is_placeholder("ONBEKEND"))
        self.assertTrue(is_placeholder(""))
        self.assertTrue(is_placeholder(None))
        self.assertTrue(is_placeholder("   "))
        self.assertFalse(is_placeholder("Quadrupel"))

    def test_parse_untappd_family_splits_on_dash(self):
        self.assertEqual(parse_untappd_family("IPA - New England"), "IPA")
        self.assertEqual(parse_untappd_family("Stout - Imperial"), "Stout")

    def test_parse_untappd_family_blank_is_none(self):
        self.assertIsNone(parse_untappd_family(""))
        self.assertIsNone(parse_untappd_family(None))

    def test_parse_untappd_family_no_separator_returns_whole_string(self):
        self.assertEqual(parse_untappd_family("Mead"), "Mead")

    def test_effective_style_passes_through_non_placeholder(self):
        beer = make_style_beer(style="Quadrupel", untappd_style="Belgian - Quad")
        self.assertEqual(effective_style(beer), "Quadrupel")

    def test_effective_style_rescues_placeholder_via_untappd_family(self):
        beer = make_style_beer(style="Overig", untappd_style="IPA - Hazy")
        self.assertEqual(effective_style(beer), "IPA")

    def test_effective_style_none_when_unrescuable(self):
        beer = make_style_beer(style="Onbekend", untappd_style="")
        self.assertIsNone(effective_style(beer))

    def test_effective_style_blank_style_is_placeholder(self):
        beer = make_style_beer(style="", untappd_style="Stout - Imperial")
        self.assertEqual(effective_style(beer), "Stout")


# ---------------------------------------------------------------------------
# Profile building
# ---------------------------------------------------------------------------

class StyleProfileTests(TestCase):
    def test_style_with_fewer_than_min_beers_is_skipped(self):
        self.assertEqual(MIN_BEERS_PER_STYLE, 3)
        make_group("RareStyle", 2, abv=7.0, price=8.0)
        profiles, _, _ = compute_style_profiles()
        self.assertNotIn("RareStyle", profiles)

    def test_style_at_min_beers_is_profiled(self):
        make_group("CommonStyle", 3, abv=7.0, price=8.0, barrel_fraction=1 / 3)
        profiles, _, _ = compute_style_profiles()
        self.assertIn("CommonStyle", profiles)
        self.assertEqual(profiles["CommonStyle"]["count"], 3)

    def test_placeholder_style_never_profiled_as_itself(self):
        make_group("Overig", 5, untappd_style="")  # unrescuable placeholder
        profiles, _, _ = compute_style_profiles()
        self.assertNotIn("Overig", profiles)
        self.assertNotIn("onbekend", [k.lower() for k in profiles])

    def test_rescued_placeholder_beers_join_the_family_profile(self):
        # 3 clean IPA beers + 2 placeholder-styled beers with an IPA family
        # untappd_style should merge into ONE 5-beer "IPA" profile.
        make_group("IPA", 3, untappd_style="IPA - West Coast", abv=6.5, price=5.0)
        make_style_beer(style="Overig", untappd_style="IPA - Hazy", abv=6.0, price=5.5)
        make_style_beer(style="", untappd_style="IPA - New England", abv=6.2, price=5.2)

        profiles, placeholder_styled_products, rescued_via_untappd = compute_style_profiles()
        self.assertIn("IPA", profiles)
        self.assertEqual(profiles["IPA"]["count"], 5)
        self.assertEqual(placeholder_styled_products, 2)
        self.assertEqual(rescued_via_untappd, 2)

    def test_placeholder_visibility_counts_exclude_non_placeholder_beers(self):
        make_group("Stout", 3, untappd_style="Stout - Imperial")
        make_style_beer(style="Overig", untappd_style="")  # unrescuable
        _, placeholder_styled_products, rescued_via_untappd = compute_style_profiles()
        self.assertEqual(placeholder_styled_products, 1)
        self.assertEqual(rescued_via_untappd, 0)

    def test_inactive_beers_excluded_from_profiles(self):
        make_group("Porter", 3, untappd_style="Porter - Baltic", is_active=False)
        profiles, _, _ = compute_style_profiles()
        self.assertNotIn("Porter", profiles)


# ---------------------------------------------------------------------------
# Family-match + content blend
# ---------------------------------------------------------------------------

class SimilarityBlendTests(TestCase):
    def test_cross_family_content_match_clears_threshold(self):
        """
        Quadrupel and Barleywine: different Untappd families, but
        IDENTICAL catalog profiles (same ABV distribution, price, barrel
        share) -> content_similarity alone should clear the threshold,
        exactly the PO's "both ~10% dark sippers" case.
        """
        make_group("Quadrupel", 3, untappd_style="Belgian Strong Dark - Quadrupel",
                   abv=10.0, price=13.0, barrel_fraction=1.0)
        make_group("Barleywine", 3, untappd_style="Barleywine - English",
                   abv=10.0, price=13.0, barrel_fraction=1.0)
        # A third, very different style purely to give the z-scoring
        # something to normalize against.
        make_group("Blond", 3, untappd_style="Belgian Blonde - Blond",
                   abv=5.0, price=2.0, barrel_fraction=0.0)

        profiles, _, _ = compute_style_profiles()
        self.assertNotEqual(profiles["Quadrupel"]["dominant_family"],
                             profiles["Barleywine"]["dominant_family"])

        rows, _, _ = compute_style_similarity_rows()
        by_pair = {(r.style, r.similar_style): r.score for r in rows}
        self.assertIn(("Quadrupel", "Barleywine"), by_pair)
        self.assertGreaterEqual(by_pair[("Quadrupel", "Barleywine")], SIMILARITY_THRESHOLD)
        # Identical profiles -> distance 0 -> content_similarity 1.0, well
        # above what the family prior alone could ever contribute.
        self.assertGreater(by_pair[("Quadrupel", "Barleywine")], FAMILY_MATCH_CEILING)

    def test_blond_vs_imperial_stout_scores_below_threshold(self):
        """Opposite ends of both ABV/content AND family -> no similarity row."""
        make_group("Blond", 3, untappd_style="Belgian Blonde - Blond",
                   abv=5.0, price=2.0, barrel_fraction=0.0)
        make_group("Imperial Stout", 3, untappd_style="Stout - Imperial",
                   abv=11.0, price=15.0, barrel_fraction=1.0)

        rows, _, _ = compute_style_similarity_rows()
        pairs = {(r.style, r.similar_style) for r in rows}
        self.assertNotIn(("Blond", "Imperial Stout"), pairs)
        self.assertNotIn(("Imperial Stout", "Blond"), pairs)

    def test_same_family_alone_can_clear_threshold_regardless_of_content(self):
        """
        Two IPA-family styles with wildly different ABV/price/barrel still
        get a similarity row from the family prior alone
        (family_match * FAMILY_MATCH_CEILING = 0.6 >= 0.35).
        """
        make_group("Session IPA", 3, untappd_style="IPA - Session",
                   abv=4.0, price=3.0, barrel_fraction=0.0)
        make_group("Triple IPA", 3, untappd_style="IPA - Triple",
                   abv=12.0, price=18.0, barrel_fraction=1.0)

        rows, _, _ = compute_style_similarity_rows()
        by_pair = {(r.style, r.similar_style): r.score for r in rows}
        self.assertIn(("Session IPA", "Triple IPA"), by_pair)
        self.assertAlmostEqual(by_pair[("Session IPA", "Triple IPA")], FAMILY_MATCH_CEILING)


# ---------------------------------------------------------------------------
# Top-N cap + atomic rebuild
# ---------------------------------------------------------------------------

class TopNAndRebuildTests(TestCase):
    def test_top_n_cap_and_descending_order(self):
        """
        Style "A" (abv 8.0) gets TOP_N + a few extra neighbor styles, each
        sharing A's family (so every pair clears the threshold) but at a
        strictly increasing ABV distance from A -> strictly decreasing
        content similarity -> only the closest TOP_N should survive,
        ranked best-first.
        """
        make_group("A", 3, untappd_style="Lager - Pilsner", abv=8.0, price=8.0)
        for i in range(TOP_N + 3):
            make_group(f"N{i}", 3, untappd_style="Lager - Pilsner",
                       abv=8.0 + (i + 1) * 0.5, price=8.0)

        rows, _, _ = compute_style_similarity_rows()
        a_rows = sorted([r for r in rows if r.style == "A"], key=lambda r: -r.score)

        self.assertEqual(len(a_rows), TOP_N)
        scores = [r.score for r in a_rows]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_rebuild_is_atomic_and_wipes_stale_rows(self):
        StyleSimilarity.objects.create(style="stale-a", similar_style="stale-b", score=0.99)
        self.assertEqual(StyleSimilarity.objects.count(), 1)

        stats = refresh_style_similarity()

        self.assertEqual(StyleSimilarity.objects.count(), 0)
        self.assertEqual(stats["rows_created"], 0)
        self.assertEqual(stats["placeholder_styled_products"], 0)
        self.assertEqual(stats["rescued_via_untappd"], 0)

    def test_rebuild_produces_fresh_rows_and_drops_old_ones(self):
        StyleSimilarity.objects.create(style="old", similar_style="irrelevant", score=0.5)
        make_group("Quadrupel", 3, untappd_style="Belgian Strong Dark - Quadrupel",
                   abv=10.0, price=13.0, barrel_fraction=1.0)
        make_group("Barleywine", 3, untappd_style="Barleywine - English",
                   abv=10.0, price=13.0, barrel_fraction=1.0)

        stats = refresh_style_similarity()

        self.assertFalse(StyleSimilarity.objects.filter(style="old").exists())
        self.assertTrue(
            StyleSimilarity.objects.filter(style="Quadrupel", similar_style="Barleywine").exists()
        )
        self.assertEqual(stats["rows_created"], 2)  # Quadrupel->Barleywine and reverse
        self.assertEqual(stats["styles_profiled"], 2)


# ---------------------------------------------------------------------------
# Affinity smoothing (RecommendationEngine)
# ---------------------------------------------------------------------------

def smoothing_profile(**overrides):
    data = make_profile_data(
        preferred_styles=[{"style": "Belgian", "avg_rating": 4.0, "count": 10}],
        style_counts={"Belgian": 10},
    )
    data.update(overrides)
    return data


class StyleSmoothingTests(TestCase):
    def setUp(self):
        # Candidate beer whose CATEGORY ("Barleywine") the user has no
        # signal for at all.
        self.candidate = make_beer(title="Unknown Barleywine", style="Barleywine",
                                    untappd_style="Barleywine - English")

    def test_unseen_similar_style_gets_capped_partial_credit(self):
        # "Quadrupel" maps to style_category "Belgian" (style_mapper.py),
        # which the user HAS signal for (avg_rating 4.0).
        StyleSimilarity.objects.create(style="Barleywine", similar_style="Quadrupel", score=0.8)
        engine = RecommendationEngine(smoothing_profile())

        score, reason = engine._score_style_smoothing(self.candidate)

        expected_fraction = (4.0 / 5.0) * 0.8  # user_signal_fraction * sim_score
        expected_raw = expected_fraction * RecommendationEngine.STYLE_MATCH_WEIGHT
        self.assertAlmostEqual(score, expected_raw)
        self.assertLessEqual(
            score,
            RecommendationEngine.STYLE_MATCH_WEIGHT * RecommendationEngine.STYLE_SMOOTHING_CAP_FRACTION,
        )
        self.assertIn("Quadrupel", reason)

    def test_partial_credit_is_capped_below_a_direct_match(self):
        # sim_score=1.0 and a perfect 5.0 avg_rating would, uncapped,
        # equal a full direct match (STYLE_MATCH_WEIGHT) — must be capped
        # at STYLE_SMOOTHING_CAP_FRACTION of that instead.
        StyleSimilarity.objects.create(style="Barleywine", similar_style="Quadrupel", score=1.0)
        engine = RecommendationEngine(smoothing_profile(
            preferred_styles=[{"style": "Belgian", "avg_rating": 5.0, "count": 10}],
        ))

        score, _ = engine._score_style_smoothing(self.candidate)

        cap = RecommendationEngine.STYLE_MATCH_WEIGHT * RecommendationEngine.STYLE_SMOOTHING_CAP_FRACTION
        self.assertAlmostEqual(score, cap)
        self.assertLess(score, RecommendationEngine.STYLE_MATCH_WEIGHT)

    def test_placeholder_styled_beer_gets_no_smoothing(self):
        placeholder_beer = make_beer(
            title="Mystery Beer", style="Overig", untappd_style="Barleywine - English",
        )
        # Even though a rescued-family row would otherwise match.
        StyleSimilarity.objects.create(style="Barleywine", similar_style="Quadrupel", score=0.9)
        engine = RecommendationEngine(smoothing_profile())

        score, reason = engine._score_style_smoothing(placeholder_beer)

        self.assertEqual(score, 0.0)
        self.assertIsNone(reason)

    def test_no_similarity_rows_scores_zero(self):
        engine = RecommendationEngine(smoothing_profile())
        score, reason = engine._score_style_smoothing(self.candidate)
        self.assertEqual(score, 0.0)
        self.assertIsNone(reason)

    def test_seen_style_is_unaffected_by_smoothing(self):
        # style_category "Belgian" (from style="Quadrupel") already has
        # direct signal -> _score_style_match must take the direct-match
        # branch, never touching smoothing, regardless of similarity rows.
        tried_beer = make_beer(title="Known Quad", style="Quadrupel")
        StyleSimilarity.objects.create(style="Quadrupel", similar_style="Barleywine", score=0.9)
        engine = RecommendationEngine(smoothing_profile())

        score, reason = engine._score_style_match(tried_beer)

        self.assertAlmostEqual(score, (4.0 / 5.0) * RecommendationEngine.STYLE_MATCH_WEIGHT)
        self.assertIn("Belgian", reason)

    def test_prefetch_costs_at_most_one_query_for_many_beers(self):
        StyleSimilarity.objects.create(style="Barleywine", similar_style="Quadrupel", score=0.8)
        other_candidate = make_beer(title="Another Unknown", style="Barleywine")
        engine = RecommendationEngine(smoothing_profile())

        with self.assertNumQueries(1):
            engine._score_style_smoothing(self.candidate)
            engine._score_style_smoothing(other_candidate)

    def test_direct_match_beer_triggers_no_style_similarity_query(self):
        tried_beer = make_beer(title="Known Quad 2", style="Quadrupel")
        engine = RecommendationEngine(smoothing_profile())
        with self.assertNumQueries(0):
            engine._score_style_match(tried_beer)


# ---------------------------------------------------------------------------
# Sixpack adjacent-pool preference
# ---------------------------------------------------------------------------

class SixpackAdjacentPreferenceTests(TestCase):
    def setUp(self):
        self.tried_quad = make_beer(title="Tried Quad", style="Quadrupel",
                                     untappd_style="Belgian Strong Dark - Quadrupel")
        self.barleywine_candidate = make_beer(
            title="Barleywine Candidate", style="Barleywine",
            untappd_style="Barleywine - English", price=Decimal("12.00"),
            untappd_rating=4.0,
        )
        self.profile = make_profile_data(
            tried_beers=[{"shopify_id": self.tried_quad.shopify_id, "name": "Tried Quad"}],
        )

    def test_prefers_style_similarity_neighbor_over_fallback(self):
        StyleSimilarity.objects.create(style="Quadrupel", similar_style="Barleywine", score=0.9)
        engine = SixpackEngine(self.profile)

        priced = Beer.objects.filter(is_active=True)
        adjacent = engine._style_similarity_adjacent(priced, fine_styles=set())

        self.assertTrue(any(
            rec.beer.shopify_id == self.barleywine_candidate.shopify_id for rec in adjacent
        ))
        match = next(
            rec for rec in adjacent
            if rec.beer.shopify_id == self.barleywine_candidate.shopify_id
        )
        self.assertEqual(match._adjacent_from, "Quadrupel")

    def test_empty_matrix_falls_back_to_nothing_from_style_similarity(self):
        # No StyleSimilarity rows at all -> this method must yield [],
        # which is exactly what triggers _build_pools' ADJACENT_STYLES
        # keyword fallback (left untouched by this change).
        engine = SixpackEngine(self.profile)
        priced = Beer.objects.filter(is_active=True)
        adjacent = engine._style_similarity_adjacent(priced, fine_styles=set())
        self.assertEqual(adjacent, [])

    def test_already_known_style_is_not_offered_as_adjacent(self):
        # A similarity row pointing back at a style the user already knows
        # must not be offered as "adjacent" (it's not new to them).
        another_quad = make_beer(title="Another Quad", style="Quadrupel")
        StyleSimilarity.objects.create(style="Quadrupel", similar_style="Quadrupel", score=0.99)
        engine = SixpackEngine(self.profile)
        priced = Beer.objects.filter(is_active=True)
        adjacent = engine._style_similarity_adjacent(priced, fine_styles=set())
        self.assertFalse(any(
            rec.beer.shopify_id == another_quad.shopify_id for rec in adjacent
        ))
