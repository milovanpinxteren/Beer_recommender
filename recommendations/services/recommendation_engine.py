"""
Beer recommendation engine.
Matches user taste profiles against beer catalog.
"""

import logging
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional
from django.db.models import Q, F, Case, When, Value, IntegerField, FloatField
from django.db.models.functions import Coalesce

from recommendations.models import Beer, BeerSimilarity
from recommendations.services import like_model
from recommendations.services.style_mapper import get_style_category
from recommendations.services.taxonomy import is_placeholder, effective_style

logger = logging.getLogger(__name__)

# Distinguishes "not yet loaded" from a legitimately cached `None` (no
# active snapshot) for the per-engine-instance model-snapshot cache below.
_UNSET = object()


@dataclass
class RecommendedBeer:
    """A recommended beer with scoring details."""
    beer: Beer
    score: float
    reasons: list = field(default_factory=list)
    is_tried: bool = False
    confidence: str = "medium"  # high, medium, low


@dataclass
class RecommendationResult:
    """Complete recommendation result for a user."""
    username: str
    recommendations: list  # List of RecommendedBeer
    tried_beers: list  # Beers user has already tried (in our catalog)
    discovery_picks: list  # New styles/breweries to explore
    profile_summary: dict
    display_name: str = ""  # Human-readable name (for email profiles)
    profile_type: str = "untappd"  # 'untappd' or 'shopify'


class RecommendationEngine:
    """
    Generates beer recommendations based on user taste profiles.

    Scoring factors:
    - Style match: User's preferred styles get high scores
    - Brewery match: Known breweries get bonus
    - ABV preference: Beers in preferred range score higher
    - Rating quality: Higher untappd ratings preferred
    - Discovery bonus: New styles get slight boost for variety
    """

    STYLE_MATCH_WEIGHT = 40
    BREWERY_MATCH_WEIGHT = 20
    ABV_MATCH_WEIGHT = 15
    RATING_WEIGHT = 20
    DISCOVERY_WEIGHT = 5
    FEEDBACK_WEIGHT = 25
    # Crowd popularity (denormalized Beer.crowd_likes/crowd_dislikes, stage 1
    # of the learning pipeline — see services/crowd.py). CROWD_MIN_OBS keeps
    # a beer with only a handful of swipes from swinging to the +/-cap on
    # noise alone; CROWD_WEIGHT caps the component's influence the same way
    # every other weight here caps its own (bounded contribution, not a
    # multiplier that can dominate the total score).
    CROWD_MIN_OBS = 3
    CROWD_WEIGHT = 12
    # Item-item similarity to the user's EXPLICIT likes (stage 2 of the
    # learning pipeline — see services/similarity.py). Cosine similarity is
    # naturally bounded to [0, 1], so multiplying by SIMILAR_WEIGHT already
    # caps this component's contribution the same way every other weight
    # here does; no extra clamping is needed.
    SIMILAR_WEIGHT = 12
    # Affinity smoothing (stage 2.5 of the learning pipeline, see
    # services/style_similarity.py). Partial credit borrowed from a
    # similar style can reach at most this fraction of what a DIRECT
    # style match would score — the user has never shown a preference
    # for this exact style, only for something nearby, so it must stay
    # strictly below a real match.
    STYLE_SMOOTHING_CAP_FRACTION = 0.7
    # Global like-model (stage 3 of the learning pipeline, see
    # services/like_model.py). sigmoid(w·x) is naturally bounded to [0, 1];
    # recentering on 0.5 and scaling by MODEL_WEIGHT caps this component's
    # contribution the same way every other weight here does. Silently 0
    # everywhere until a trained snapshot clears the quality gates.
    MODEL_WEIGHT = 15

    def __init__(self, profile_data: dict, feedback: dict = None):
        self.profile = profile_data
        self.preferred_styles = {
            s["style"]: s for s in profile_data.get("preferred_styles", [])
        }
        self.preferred_breweries = {
            b["brewery"]: b for b in profile_data.get("preferred_breweries", [])
        }
        self.style_counts = profile_data.get("style_counts", {})
        self.brewery_counts = profile_data.get("brewery_counts", {})
        self.abv_pref = profile_data.get("abv_preference", {})
        self.avg_rating = profile_data.get("avg_rating", 3.5)

        # Build tried beers lookup for matching
        self.tried_beers = profile_data.get("tried_beers", [])
        self.tried_beer_urls = set()
        self.tried_beer_names = {}  # normalized name -> {brewery, rating}
        for tb in self.tried_beers:
            if tb.get("url"):
                self.tried_beer_urls.add(tb["url"].lower())
            if tb.get("name"):
                # Normalize name for fuzzy matching
                key = self._normalize_beer_name(tb["name"], tb.get("brewery", ""))
                self.tried_beer_names[key] = tb

        # Explicit per-request swipe feedback ("Bierhoppen"). Stateless: the
        # ids are only used to shape this one response, nothing is stored.
        self._prepare_feedback(feedback)

        # Similar-to-likes lookup (stage 2 of the learning pipeline, see
        # services/similarity.py). NOT built eagerly here — a constructor
        # that never scores a beer (e.g. the stage-1 feedback-normalization
        # tests) must not pay for a BeerSimilarity query it never needs, and
        # this keeps __init__'s query count unchanged from before stage 2.
        # Instead it's a lazily-computed, cached property (see
        # `_similar_to_likes_scores` below): the FIRST beer scored in a
        # request triggers at most one query, every later beer in the same
        # request reuses the cached dict.
        self._similar_to_likes_scores_cache = None

        # Style-similarity lookup (stage 2.5 of the learning pipeline, see
        # services/style_similarity.py). Same lazy/cached idiom as
        # `_similar_to_likes_scores` above: not built in the constructor
        # (a request that never hits the smoothing branch of
        # _score_style_match must not pay for a query it never needs),
        # just a cached property populated on first use and reused for
        # every beer scored in this engine instance's lifetime.
        self._style_similarity_map_cache = None

        # Like-model snapshot (stage 3). Same lazy/cached idiom as above:
        # at most ONE call into the module-level TTL cache
        # (like_model.get_active_snapshot_cached) per engine instance,
        # reused for every beer scored. `_UNSET` (not None) marks "not
        # loaded yet", since None is itself a valid cached result (no
        # active snapshot).
        self._model_snapshot_cache = _UNSET
        self._model_base_context_cache = None

    # ------------------------------------------------------------------
    # Explicit feedback (inline per request, never persisted)

    @staticmethod
    def _normalize_feedback_ids(values) -> set:
        """
        Coerce incoming ids to the string form used by Beer.shopify_id.
        Accepts strings or ints; blanks and Nones are dropped.
        """
        normalized = set()
        for value in values or []:
            if value is None:
                continue
            text = str(value).strip()
            if text:
                normalized.add(text)
        return normalized

    def _prepare_feedback(self, feedback: dict = None):
        """
        Resolve feedback ids against the local catalog in one query and build
        the id sets + per-style-category tallies used by scoring.

        `skipped_ids` ("ken ik niet") is accepted and normalized but is
        deliberately NOT used in scoring or candidate selection yet.
        """
        feedback = feedback or {}

        requested_liked = self._normalize_feedback_ids(feedback.get("liked_ids"))
        requested_disliked = self._normalize_feedback_ids(feedback.get("disliked_ids"))
        self.skipped_ids = self._normalize_feedback_ids(feedback.get("skipped_ids"))

        self.liked_ids = set()
        self.disliked_ids = set()
        self.liked_style_counts = {}
        self.disliked_style_counts = {}

        if not requested_liked and not requested_disliked:
            return

        rows = Beer.objects.filter(
            shopify_id__in=requested_liked | requested_disliked
        ).values_list("shopify_id", "style_category")

        for shopify_id, style_category in rows:
            key = str(shopify_id).strip()
            # An id sent in both lists counts in both tallies (net 0) and is
            # still hard-excluded as a dislike.
            if key in requested_liked:
                self.liked_ids.add(key)
                if style_category:
                    self.liked_style_counts[style_category] = (
                        self.liked_style_counts.get(style_category, 0) + 1
                    )
            if key in requested_disliked:
                self.disliked_ids.add(key)
                if style_category:
                    self.disliked_style_counts[style_category] = (
                        self.disliked_style_counts.get(style_category, 0) + 1
                    )

    def _score_explicit_feedback(self, beer: Beer) -> tuple[float, str]:
        """
        Score the beer's style against the user's explicit swipes.

        Scales with agreement: a style the user consistently liked approaches
        +FEEDBACK_WEIGHT, a consistently disliked one -FEEDBACK_WEIGHT. The
        max(..., 3) divisor damps a single swipe so one tap cannot dominate.
        Like the engine's other components, only the positive case produces a
        user-facing reason.
        """
        style_cat = beer.style_category
        liked = self.liked_style_counts.get(style_cat, 0)
        disliked = self.disliked_style_counts.get(style_cat, 0)

        if liked + disliked == 0:
            return 0, None

        net = (liked - disliked) / max(liked + disliked, 3)
        net = max(-1.0, min(1.0, net))
        score = net * self.FEEDBACK_WEIGHT

        if net > 0:
            return score, f"Matches beers you liked while swiping: {style_cat}"
        return score, None

    # ------------------------------------------------------------------
    # Similarity to explicit likes (stage 2 of the learning pipeline)

    @property
    def _similar_to_likes_scores(self) -> dict:
        """
        Lazily computed and cached for the lifetime of this engine instance:
        the first beer scored triggers at most ONE BeerSimilarity query (or
        none at all when there are no liked ids), and every later beer
        scored in the same request reuses the cached dict instead of
        querying again.
        """
        if self._similar_to_likes_scores_cache is None:
            self._similar_to_likes_scores_cache = self._build_similar_to_likes_scores()
        return self._similar_to_likes_scores_cache

    def _build_similar_to_likes_scores(self) -> dict:
        """
        For every beer that's a similarity neighbor of one of the user's
        liked beers, keep the BEST (max) similarity score across all of
        those liked beers. Keyed by `similar_product_id` so
        _score_similar_to_likes is a plain dict lookup per candidate beer.
        """
        if not self.liked_ids:
            return {}

        best_scores: dict[str, float] = {}
        rows = BeerSimilarity.objects.filter(
            shopify_product_id__in=self.liked_ids
        ).values_list("similar_product_id", "score")

        for similar_id, score in rows:
            if score > best_scores.get(similar_id, float("-inf")):
                best_scores[similar_id] = score

        return best_scores

    def _score_similar_to_likes(self, beer: Beer) -> tuple[float, str]:
        """
        Score a beer by its item-item similarity to the user's EXPLICITLY
        liked beers only.

        Only `liked_ids` is used here, not the broader "tried" profile data
        (Untappd/order-history tried beers) — likes are an unambiguous
        explicit positive, while "tried" mixes likes, dislikes, and
        indifference together and would be a noisier signal to boost on.
        """
        beer_id = str(beer.shopify_id or "").strip()
        score = self._similar_to_likes_scores.get(beer_id)
        if not score:
            return 0.0, None
        return score * self.SIMILAR_WEIGHT, "Similar to beers you liked"

    def _score_style_match(self, beer: Beer) -> tuple[float, str]:
        """Score how well beer's style matches user preference."""
        style_cat = beer.style_category

        if style_cat in self.preferred_styles:
            pref = self.preferred_styles[style_cat]
            # Scale by how much they like this style
            score = (pref["avg_rating"] / 5.0) * self.STYLE_MATCH_WEIGHT
            return score, f"Matches preferred style: {style_cat} (avg {pref['avg_rating']})"

        # Tried but not preferred
        if style_cat in self.style_counts:
            return self.STYLE_MATCH_WEIGHT * 0.3, f"You've tried {style_cat} before"

        # Never tried this CATEGORY at all — before falling back to the
        # flat discovery score, see if partial credit can be borrowed from
        # a similar style the user DOES have signal for (stage 2.5).
        smoothed_score, smoothed_reason = self._score_style_smoothing(beer)
        if smoothed_score > 0:
            return smoothed_score, smoothed_reason

        # Never tried - discovery opportunity
        return self.STYLE_MATCH_WEIGHT * 0.1, f"New style to explore: {style_cat}"

    # ------------------------------------------------------------------
    # Affinity smoothing via StyleSimilarity (stage 2.5 of the learning
    # pipeline, see services/style_similarity.py)

    @property
    def _style_similarity_map(self) -> dict:
        """
        Lazily computed and cached for the lifetime of this engine
        instance: the first beer that needs smoothing triggers at most
        ONE StyleSimilarity query, every later beer reuses the cached
        dict. The whole table is small (styles x top-8 rows), so it's
        fetched in full rather than filtered per-lookup.
        """
        if self._style_similarity_map_cache is None:
            self._style_similarity_map_cache = self._build_style_similarity_map()
        return self._style_similarity_map_cache

    @staticmethod
    def _build_style_similarity_map() -> dict:
        from recommendations.models import StyleSimilarity

        mapping = defaultdict(list)
        rows = StyleSimilarity.objects.all().values_list("style", "similar_style", "score")
        for style, similar_style, score in rows:
            mapping[style].append((similar_style, score))
        return dict(mapping)

    def _user_signal_fraction(self, style_category: str) -> float:
        """
        The same [0, 1] fraction _score_style_match's direct-match/
        tried-not-preferred branches scale STYLE_MATCH_WEIGHT by, exposed
        standalone so smoothing can reuse it for a NEIGHBOR style's
        category without duplicating the weight multiplication.
        """
        if style_category in self.preferred_styles:
            return self.preferred_styles[style_category]["avg_rating"] / 5.0
        if style_category in self.style_counts:
            return 0.3
        return 0.0

    def _score_style_smoothing(self, beer: Beer) -> tuple[float, str]:
        """
        Partial credit for a beer whose category the user has NO signal
        for, borrowed from a similar style they DO have signal for:
        smoothed_fraction = max over neighbor styles s of
        (user_signal_fraction(category_of(s)) * StyleSimilarity.score).

        Placeholder-styled beers ('', 'Overig', 'Onbekend' — see
        services/taxonomy.py) get NO smoothing at all, even though some
        of them could be "rescued" to an Untappd family for OTHER
        purposes (building the matrix itself, see effective_style).
        Smoothing a placeholder beer here would quietly paper over a
        Shopify data-quality gap that refresh_style_similarity's
        placeholder_styled_products count is deliberately surfacing —
        the gap should show up as weak/flat scoring, not be smoothed away.
        """
        if is_placeholder(beer.style):
            return 0.0, None

        style_key = effective_style(beer)  # == beer.style, not placeholder here
        if not style_key:
            return 0.0, None

        neighbors = self._style_similarity_map.get(style_key, [])
        if not neighbors:
            return 0.0, None

        best_fraction = 0.0
        best_neighbor = None
        for similar_style, sim_score in neighbors:
            category = get_style_category(soort_bier=similar_style)
            fraction = self._user_signal_fraction(category) * sim_score
            if fraction > best_fraction:
                best_fraction = fraction
                best_neighbor = similar_style

        if best_fraction <= 0:
            return 0.0, None

        raw_score = best_fraction * self.STYLE_MATCH_WEIGHT
        cap = self.STYLE_SMOOTHING_CAP_FRACTION * self.STYLE_MATCH_WEIGHT
        score = min(raw_score, cap)
        return score, f"Related to a style you like: {best_neighbor}"

    # ------------------------------------------------------------------
    # Global like-model (stage 3 of the learning pipeline, see
    # services/like_model.py)

    @property
    def _model_snapshot(self):
        if self._model_snapshot_cache is _UNSET:
            self._model_snapshot_cache = like_model.get_active_snapshot_cached()
        return self._model_snapshot_cache

    @property
    def _model_base_context(self) -> dict:
        """
        The part of the like-model's user-context that doesn't depend on
        the candidate beer, built once from state the engine already
        resolved for explicit-feedback scoring (see `_prepare_feedback`)
        -- zero extra queries. `user_style_like_rate` is added per-beer in
        `_score_model` since it depends on the candidate's style_category.
        See services/like_model.py's module docstring for why this is a
        deliberately coarser/zero-query stand-in for training's
        leave-one-out, effective_style-keyed context.
        """
        if self._model_base_context_cache is None:
            liked = len(self.liked_ids)
            disliked = len(self.disliked_ids)
            self._model_base_context_cache = {
                "user_overall_like_rate": like_model.laplace_rate(liked, disliked),
                "user_swipe_count_log": math.log1p(liked + disliked),
                "source_member": 1.0,
                # The engine's feedback resolution never fetches liked
                # beers' prices (only shopify_id + style_category), so
                # this context feature is always unavailable at
                # inference -- neutral, never a crash.
                "price_delta_z": 0.0,
                "price_delta_missing": 1.0,
            }
        return self._model_base_context_cache

    def _score_model(self, beer: Beer) -> tuple[float, str]:
        """
        Score a beer with the active global like-model snapshot, if any.
        Returns (0.0, None) when there is no active snapshot -- the
        component is silently off until a trained model clears the
        quality gates (see like_model.train_like_model).
        """
        snapshot = self._model_snapshot
        if snapshot is None:
            return 0.0, None

        context = dict(self._model_base_context)
        liked_s = self.liked_style_counts.get(beer.style_category, 0)
        disliked_s = self.disliked_style_counts.get(beer.style_category, 0)
        context["user_style_like_rate"] = like_model.laplace_rate(liked_s, disliked_s)

        features = {**like_model.beer_content_features(beer, snapshot.feature_spec), **context}
        probability = like_model.sigmoid(like_model.score_vector(features, snapshot.coefficients))
        score = (probability - 0.5) * 2 * self.MODEL_WEIGHT

        if score > self.MODEL_WEIGHT * 0.5:
            return score, "Matches your taste profile"
        return score, None

    def _score_brewery_match(self, beer: Beer) -> tuple[float, str]:
        """Score brewery familiarity and preference."""
        brewery = beer.vendor

        if brewery in self.preferred_breweries:
            pref = self.preferred_breweries[brewery]
            score = (pref["avg_rating"] / 5.0) * self.BREWERY_MATCH_WEIGHT
            return score, f"From preferred brewery: {brewery}"

        if brewery in self.brewery_counts:
            return self.BREWERY_MATCH_WEIGHT * 0.5, f"Known brewery: {brewery}"

        return 0, None

    def _score_abv_match(self, beer: Beer) -> tuple[float, str]:
        """Score how well ABV matches user preference."""
        if not beer.abv or not self.abv_pref.get("avg"):
            return self.ABV_MATCH_WEIGHT * 0.5, None

        pref_min = self.abv_pref.get("preferred_min", self.abv_pref.get("min", 4))
        pref_max = self.abv_pref.get("preferred_max", self.abv_pref.get("max", 10))
        pref_avg = self.abv_pref.get("avg", 6)

        if pref_min <= beer.abv <= pref_max:
            # Perfect range
            distance = abs(beer.abv - pref_avg)
            score = self.ABV_MATCH_WEIGHT * (1 - distance / 10)
            return max(score, self.ABV_MATCH_WEIGHT * 0.7), f"ABV {beer.abv}% in your preferred range"

        # Outside preferred range
        if beer.abv < pref_min:
            distance = pref_min - beer.abv
        else:
            distance = beer.abv - pref_max

        score = max(0, self.ABV_MATCH_WEIGHT * (1 - distance / 5))
        return score, None

    def _score_rating(self, beer: Beer) -> tuple[float, str]:
        """Score based on Untappd community rating."""
        if not beer.untappd_rating:
            return self.RATING_WEIGHT * 0.5, None

        # User's threshold - recommend beers above their average
        threshold = max(self.avg_rating - 0.5, 3.0)

        if beer.untappd_rating >= threshold:
            # Scale from threshold to 5.0
            score = ((beer.untappd_rating - threshold) / (5.0 - threshold)) * self.RATING_WEIGHT
            score = min(score, self.RATING_WEIGHT)

            if beer.untappd_rating >= 4.0:
                return score, f"Highly rated: {beer.untappd_rating}/5"
            return score, None

        return 0, None

    def _score_discovery(self, beer: Beer) -> tuple[float, str]:
        """Score for discovering new styles/breweries."""
        style_cat = beer.style_category
        brewery = beer.vendor

        is_new_style = style_cat not in self.style_counts
        is_new_brewery = brewery not in self.brewery_counts

        if is_new_style and is_new_brewery:
            return self.DISCOVERY_WEIGHT, "New style and brewery to discover"
        elif is_new_style:
            return self.DISCOVERY_WEIGHT * 0.7, "New style to discover"
        elif is_new_brewery:
            return self.DISCOVERY_WEIGHT * 0.5, None

        return 0, None

    def _score_crowd(self, beer: Beer) -> tuple[float, str]:
        """
        Score the beer's crowd-popularity signal from swipe data.

        `obs` below CROWD_MIN_OBS means too few swipes to trust — contribute
        nothing rather than let a single early like/dislike swing the score.
        Otherwise a Laplace-smoothed like ratio ((likes + 1) / (obs + 2))
        centered on 0.5 and scaled to [-1, 1] * CROWD_WEIGHT: a beer nobody
        has swiped on yet, or one swiped on evenly, scores 0; a crowd
        favorite approaches +CROWD_WEIGHT, a crowd reject approaches
        -CROWD_WEIGHT.
        """
        obs = beer.crowd_likes + beer.crowd_dislikes
        if obs < self.CROWD_MIN_OBS:
            return 0.0, None

        ratio = (beer.crowd_likes + 1) / (obs + 2)
        score = (ratio - 0.5) * 2 * self.CROWD_WEIGHT

        if score > 0:
            return score, "Popular with other swipers"
        return score, None

    def score_beer(self, beer: Beer) -> RecommendedBeer:
        """Calculate total recommendation score for a beer."""
        total_score = 0
        reasons = []

        # Style match
        style_score, style_reason = self._score_style_match(beer)
        total_score += style_score
        if style_reason:
            reasons.append(style_reason)

        # Brewery match
        brewery_score, brewery_reason = self._score_brewery_match(beer)
        total_score += brewery_score
        if brewery_reason:
            reasons.append(brewery_reason)

        # ABV match
        abv_score, abv_reason = self._score_abv_match(beer)
        total_score += abv_score
        if abv_reason:
            reasons.append(abv_reason)

        # Rating quality
        rating_score, rating_reason = self._score_rating(beer)
        total_score += rating_score
        if rating_reason:
            reasons.append(rating_reason)

        # Discovery bonus
        discovery_score, discovery_reason = self._score_discovery(beer)
        total_score += discovery_score
        if discovery_reason:
            reasons.append(discovery_reason)

        # Explicit swipe feedback (no-op when the request carried none)
        feedback_score, feedback_reason = self._score_explicit_feedback(beer)
        total_score += feedback_score
        if feedback_reason:
            reasons.append(feedback_reason)

        # Crowd popularity (denormalized nightly from all users' swipes)
        crowd_score, crowd_reason = self._score_crowd(beer)
        total_score += crowd_score
        if crowd_reason:
            reasons.append(crowd_reason)

        # Similar to beers the user explicitly liked (stage 2 of the
        # learning pipeline, see services/similarity.py)
        similar_score, similar_reason = self._score_similar_to_likes(beer)
        total_score += similar_score
        if similar_reason:
            reasons.append(similar_reason)

        # Global like-model (stage 3 of the learning pipeline, see
        # services/like_model.py). 0 everywhere until a trained snapshot
        # clears the quality gates.
        model_score, model_reason = self._score_model(beer)
        total_score += model_score
        if model_reason:
            reasons.append(model_reason)

        # Determine confidence
        confidence = "medium"
        if style_score > self.STYLE_MATCH_WEIGHT * 0.7:
            confidence = "high"
        elif beer.style_category not in self.style_counts:
            confidence = "low"

        # Check if user has tried this beer
        is_tried, user_rating = self._check_if_tried(beer)

        if is_tried:
            if user_rating:
                reasons.insert(0, f"You've tried this! You rated it {user_rating}/5")
            else:
                reasons.insert(0, "You've tried this beer before")

        return RecommendedBeer(
            beer=beer,
            score=round(total_score, 2),
            reasons=reasons,
            is_tried=is_tried,
            confidence=confidence,
        )

    def _normalize_beer_name(self, name: str, brewery: str = "") -> str:
        """Normalize beer name for matching."""
        # Lowercase and remove special chars
        normalized = name.lower()
        normalized = re.sub(r'[^\w\s]', '', normalized)
        normalized = re.sub(r'\s+', ' ', normalized).strip()
        # Add brewery for uniqueness
        if brewery:
            brewery_norm = re.sub(r'[^\w\s]', '', brewery.lower())
            normalized = f"{brewery_norm}|{normalized}"
        return normalized

    def _check_if_tried(self, beer: Beer) -> tuple[bool, Optional[float]]:
        """Check if user has tried this specific beer. Returns (is_tried, user_rating)."""
        # Method 0: Explicit swipe feedback. Shopify ids are exact, so they
        # beat the fuzzy name heuristics below and are checked first.
        beer_id = str(beer.shopify_id or "").strip()
        if beer_id and (beer_id in self.liked_ids or beer_id in self.disliked_ids):
            return True, None

        # Method 1: Match by Untappd URL
        if beer.untappd_url:
            # Extract URL from JSON if needed
            url = beer.untappd_url.lower()
            if "untappd.com/b/" in url:
                for tried_url in self.tried_beer_urls:
                    if "untappd.com/b/" in tried_url:
                        # Compare beer slugs
                        beer_slug = url.split("/b/")[-1].split("/")[0] if "/b/" in url else ""
                        tried_slug = tried_url.split("/b/")[-1].split("/")[0] if "/b/" in tried_url else ""
                        if beer_slug and tried_slug and beer_slug == tried_slug:
                            # Find the rating
                            for tb in self.tried_beers:
                                if tb.get("url") and tried_slug in tb["url"].lower():
                                    return True, tb.get("rating")
                            return True, None

        # Method 2: Fuzzy match by name + brewery
        beer_key = self._normalize_beer_name(beer.title, beer.vendor)
        if beer_key in self.tried_beer_names:
            return True, self.tried_beer_names[beer_key].get("rating")

        # Method 3: Partial name matching for common patterns
        for tried_key, tried_data in self.tried_beer_names.items():
            tried_name = tried_data.get("name", "").lower()
            beer_title_lower = beer.title.lower()
            # Check if the tried beer name is substantially in our beer title
            if tried_name and len(tried_name) > 5:
                if tried_name in beer_title_lower or beer_title_lower in tried_name:
                    return True, tried_data.get("rating")

        return False, None

    def get_recommendations(
        self,
        limit: int = 10,
        include_out_of_stock: bool = False,
        style_filter: str = None,
        country_filter: str = None,
        price_max: float = None,
    ) -> RecommendationResult:
        """
        Generate personalized recommendations.

        Args:
            limit: Number of recommendations to return
            include_out_of_stock: Include out of stock beers
            style_filter: Filter to specific style category
            country_filter: Filter to specific country/region
            price_max: Maximum price filter
        """
        # Build base queryset - only include active products
        queryset = Beer.objects.filter(is_active=True)

        # Only recommend beers with Untappd data - we need this to make good recommendations
        queryset = queryset.filter(untappd_rating__isnull=False)

        if not include_out_of_stock:
            queryset = queryset.filter(in_stock=True)

        if style_filter:
            queryset = queryset.filter(style_category=style_filter)

        if country_filter:
            queryset = queryset.filter(
                Q(country=country_filter) | Q(country_region=country_filter)
            )

        if price_max:
            queryset = queryset.filter(price__lte=price_max)

        # Explicitly disliked beers are never candidates
        if self.disliked_ids:
            queryset = queryset.exclude(shopify_id__in=self.disliked_ids)

        # Pre-filter to likely candidates for efficiency
        # Prioritize user's known styles and highly-rated beers
        preferred_style_list = list(self.preferred_styles.keys())

        if preferred_style_list:
            # Get mix of preferred styles and top-rated
            style_matches = queryset.filter(style_category__in=preferred_style_list)
            top_rated = queryset.filter(untappd_rating__gte=4.0)
            discovery = queryset.exclude(
                style_category__in=list(self.style_counts.keys())
            ).filter(untappd_rating__gte=3.8)

            # Combine and dedupe
            candidate_ids = set(
                list(style_matches.values_list("id", flat=True)[:200]) +
                list(top_rated.values_list("id", flat=True)[:100]) +
                list(discovery.values_list("id", flat=True)[:50])
            )
            candidates = Beer.objects.filter(id__in=candidate_ids)
        else:
            # No preferences yet - use top rated
            candidates = queryset.filter(untappd_rating__gte=3.5)[:200]

        # Score all candidates
        scored_beers = []
        for beer in candidates:
            scored = self.score_beer(beer)
            scored_beers.append(scored)

        # Sort by score
        scored_beers.sort(key=lambda x: x.score, reverse=True)

        # Separate tried vs new
        tried_beers = [b for b in scored_beers if b.is_tried]
        new_beers = [b for b in scored_beers if not b.is_tried]

        # Get discovery picks (new styles)
        discovery_picks = [
            b for b in new_beers
            if b.confidence == "low" and b.beer.untappd_rating and b.beer.untappd_rating >= 4.0
        ][:3]

        # Main recommendations - mix of high confidence and some discovery
        main_recs = new_beers[:limit]

        return RecommendationResult(
            username=self.profile.get("username", ""),
            recommendations=main_recs,
            tried_beers=tried_beers[:5],
            discovery_picks=discovery_picks,
            profile_summary={
                "total_checkins": self.profile.get("total_checkins", 0),
                "unique_beers": self.profile.get("unique_beers", 0),
                "top_styles": [s["style"] for s in list(self.preferred_styles.values())[:5]],
                "avg_rating": self.avg_rating,
                "abv_range": f"{self.abv_pref.get('preferred_min', '?')}-{self.abv_pref.get('preferred_max', '?')}%",
            },
        )


def get_recommendations_for_user(
    username: str,
    limit: int = 10,
    force_refresh: bool = False,
    feedback: dict = None,
    **filters
) -> Optional[RecommendationResult]:
    """
    Main entry point: Get recommendations for an Untappd user.

    Args:
        username: Untappd username
        limit: Number of recommendations
        force_refresh: Force re-scrape of profile
        feedback: Optional inline swipe feedback
            {liked_ids, disliked_ids, skipped_ids} — never persisted
        **filters: Additional filters (style_filter, country_filter, price_max)
    """
    from recommendations.services.untappd_scraper import get_or_create_profile

    # Get or build user profile
    profile_data = get_or_create_profile(username, force_refresh=force_refresh)

    if not profile_data:
        logger.warning(f"Could not get profile for {username}")
        return None

    # Generate recommendations
    engine = RecommendationEngine(profile_data, feedback=feedback)
    return engine.get_recommendations(limit=limit, **filters)


def get_recommendations_for_email(
    email: str,
    limit: int = 10,
    force_refresh: bool = False,
    feedback: dict = None,
    **filters
) -> Optional[RecommendationResult]:
    """
    Get recommendations for a customer based on their Shopify order history.

    Args:
        email: Customer email address
        limit: Number of recommendations
        force_refresh: Force re-fetch of order history
        feedback: Optional inline swipe feedback
            {liked_ids, disliked_ids, skipped_ids} — never persisted
        **filters: Additional filters (style_filter, country_filter, price_max)
    """
    from recommendations.services.shopify_customer import get_or_create_profile_from_email

    # Get or build customer profile from order history
    profile_data = get_or_create_profile_from_email(email, force_refresh=force_refresh)

    if not profile_data:
        logger.warning(f"Could not get profile for email {email}")
        return None

    # Generate recommendations using same engine
    engine = RecommendationEngine(profile_data, feedback=feedback)
    result = engine.get_recommendations(limit=limit, **filters)

    # Set profile type info for the frontend
    result.profile_type = "shopify"
    result.display_name = profile_data.get("display_name", email)

    return result
