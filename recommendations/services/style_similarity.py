"""
Style-level similarity matrix (stage 2.5 of the learning pipeline).

Styles are currently atoms in recommendation scoring: a quadrupel-lover
gets zero credit toward barleywine, even though catalog-wise the two are
close cousins (both ~10% dark sippers). This module builds StyleSimilarity
from two AUTOMATIC sources (a third, behavioral one, comes later) so
scoring can smooth across related styles — see
recommendation_engine.py:_score_style_smoothing — and the sixpack
adjacent pool can prefer data-driven neighbors over the hand-made
ADJACENT_STYLES map — see sixpack_engine.py.

Both sources are computed per EFFECTIVE style (services/taxonomy.py:
effective_style) over ACTIVE beers:

1. Untappd family taxonomy. `Beer.untappd_style` strings are structured
   "Family - Subfamily" ("IPA - New England", "Stout - Imperial"). Two
   styles whose DOMINANT parsed family agrees (parse_untappd_family,
   majority vote across the style's beers, ties broken alphabetically for
   determinism) get a strong prior: family_match = 1.0.

2. Content-feature distance. Each style is represented by its catalog
   profile: mean/std ABV, median price, and the share of its beers with
   `rijpingsmethode` set (a barrel-aged beer is a different drinking
   occasion regardless of style name). Deliberately NOT a feature:
   mean untappd_rating — quality is not identity, and using it would
   cluster "styles with good beers" together rather than "styles that
   taste/feel similar", which is the whole point here. Features are
   z-scored across all profiled styles (missing values imputed to that
   feature's own cross-style mean, i.e. z=0 — "unknown" is neutral, not
   penalized) and compared with a simple, bounded, monotonic kernel:
   content_similarity = 1 / (1 + euclidean_distance). No particular
   reason to prefer a Gaussian kernel here — this needs no extra
   bandwidth parameter to tune and is easy to reason about at the
   extremes (identical profiles -> 1.0, distance -> 0 as styles diverge).

Blend: `score = max(family_match * FAMILY_MATCH_CEILING, content_similarity)`.
Taxonomy is a strong prior — when Untappd itself calls two styles the same
family, that alone should produce a solid similarity score. Content
distance can only RAISE a cross-family pair's score (catching exactly the
Quadrupel/Barleywine case the PO wants — different style_category today,
same drinking occasion), never erase a same-family tie down to whatever
the content math happens to compute.

Placeholder hygiene (hard rule): a style value in
taxonomy.PLACEHOLDER_VALUES never gets a row or column here — it is
excluded at the source (effective_style returns None for an
unrescuable placeholder beer, see _collect_style_data below), so nothing
ever smooths into or out of a style we don't actually know.
"""

import logging
import math
from collections import defaultdict
from itertools import combinations
from statistics import mean, median, pstdev

from django.db import transaction

from recommendations.services.taxonomy import (
    effective_style,
    is_placeholder,
    parse_untappd_family,
)

logger = logging.getLogger(__name__)

# A style needs at least this many beers to estimate a distribution from —
# a 1-beer "style" has no std/median worth trusting (std would be 0 by
# construction, not because the style is actually narrow).
MIN_BEERS_PER_STYLE = 3

# Ceiling applied to the family-match prior in the max-blend (see module
# docstring). Content similarity alone can exceed this (catching the
# cross-family Quadrupel/Barleywine case); a family tie alone is capped
# here rather than at 1.0 so a near-perfect content match can still edge
# a same-family-but-otherwise-different pair higher.
FAMILY_MATCH_CEILING = 0.6

# Below this, two styles are not worth smoothing between at all.
SIMILARITY_THRESHOLD = 0.35

# Kept neighbors per style, same idiom as BeerSimilarity's TOP_N.
TOP_N = 8

FEATURE_KEYS = ("mean_abv", "std_abv", "median_price", "barrel_share")


def _collect_style_data():
    """
    One pass over active beers: groups them by effective_style (skipping
    beers with no usable style at all) AND counts the Shopify
    cleanup-opportunity numbers the PO wants visibility into:

    - placeholder_styled_products: active beers whose RAW `style` field is
      a placeholder ('', 'Overig', 'Onbekend').
    - rescued_via_untappd: of those, how many got a usable style anyway
      because their Untappd family could be parsed out.

    Returns (groups, placeholder_styled_products, rescued_via_untappd).
    """
    from recommendations.models import Beer

    groups = defaultdict(list)
    placeholder_styled_products = 0
    rescued_via_untappd = 0

    beers = Beer.objects.filter(is_active=True).only(
        "id", "style", "untappd_style", "abv", "price", "rijpingsmethode"
    )
    for beer in beers:
        if is_placeholder(beer.style):
            placeholder_styled_products += 1
            if parse_untappd_family(beer.untappd_style):
                rescued_via_untappd += 1

        style = effective_style(beer)
        if style is None:
            continue
        groups[style].append(beer)

    return groups, placeholder_styled_products, rescued_via_untappd


def _dominant_family(beers) -> str:
    """
    Majority parsed Untappd family among `beers`. None when none of them
    have a parseable one. Ties broken alphabetically for a deterministic
    result (matters for test stability, not for correctness).
    """
    counts = defaultdict(int)
    for beer in beers:
        family = parse_untappd_family(beer.untappd_style)
        if family:
            counts[family] += 1
    if not counts:
        return None
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _style_profile(beers) -> dict:
    """Raw (not yet normalized) feature profile for one style's beers."""
    abv_values = [b.abv for b in beers if b.abv is not None]
    prices = [float(b.price) for b in beers if b.price is not None]
    barrel_count = sum(1 for b in beers if (b.rijpingsmethode or "").strip())

    return {
        "count": len(beers),
        "dominant_family": _dominant_family(beers),
        "mean_abv": mean(abv_values) if abv_values else None,
        "std_abv": pstdev(abv_values) if len(abv_values) >= 2 else (0.0 if abv_values else None),
        "median_price": median(prices) if prices else None,
        "barrel_share": barrel_count / len(beers) if beers else 0.0,
    }


def compute_style_profiles():
    """
    Build per-style catalog profiles over ACTIVE beers via effective_style.

    Styles with fewer than MIN_BEERS_PER_STYLE beers are skipped entirely
    (not profiled, so they can never appear in StyleSimilarity).

    Returns (profiles, placeholder_styled_products, rescued_via_untappd).
    """
    groups, placeholder_styled_products, rescued_via_untappd = _collect_style_data()

    profiles = {
        style: _style_profile(beers)
        for style, beers in groups.items()
        if len(beers) >= MIN_BEERS_PER_STYLE
    }

    return profiles, placeholder_styled_products, rescued_via_untappd


def _normalized_vectors(profiles: dict) -> dict:
    """
    z-score each content feature across all profiled styles. A missing
    (None) raw value is imputed to that feature's own cross-style mean
    BEFORE z-scoring, which makes its z-score exactly 0 — "we don't know"
    is treated as neutral, not as an outlier in either direction.

    A feature with zero cross-style variance gets its std floored to 1.0
    purely to avoid a division by zero; the numerator is 0 for every style
    in that case too; so the floor value never actually affects any score.
    """
    styles = list(profiles.keys())

    imputed = {}
    feature_mean = {}
    feature_std = {}
    for key in FEATURE_KEYS:
        raw = [profiles[style][key] for style in styles]
        known = [v for v in raw if v is not None]
        gm = mean(known) if known else 0.0
        feature_mean[key] = gm
        imputed[key] = [v if v is not None else gm for v in raw]
        gs = pstdev(imputed[key]) if len(imputed[key]) >= 2 else 0.0
        feature_std[key] = gs if gs > 0 else 1.0

    vectors = {}
    for i, style in enumerate(styles):
        vectors[style] = tuple(
            (imputed[key][i] - feature_mean[key]) / feature_std[key]
            for key in FEATURE_KEYS
        )
    return vectors


def _content_similarity(vec_a: tuple, vec_b: tuple) -> float:
    """Bounded (0, 1], monotonically decreasing in distance. See module docstring."""
    distance = math.sqrt(sum((a - b) ** 2 for a, b in zip(vec_a, vec_b)))
    return 1.0 / (1.0 + distance)


def compute_style_similarity_rows():
    """
    Build the full StyleSimilarity row set (NOT saved) from the current
    catalog.

    Returns (rows, placeholder_styled_products, rescued_via_untappd).
    """
    from recommendations.models import StyleSimilarity

    profiles, placeholder_styled_products, rescued_via_untappd = compute_style_profiles()
    vectors = _normalized_vectors(profiles)
    styles = list(profiles.keys())

    neighbors = defaultdict(list)  # style -> [(score, other_style), ...]

    for a, b in combinations(styles, 2):
        family_a = profiles[a]["dominant_family"]
        family_b = profiles[b]["dominant_family"]
        family_match = 1.0 if family_a and family_b and family_a == family_b else 0.0
        content_sim = _content_similarity(vectors[a], vectors[b])
        score = max(family_match * FAMILY_MATCH_CEILING, content_sim)

        if score < SIMILARITY_THRESHOLD:
            continue
        neighbors[a].append((score, b))
        neighbors[b].append((score, a))

    rows = []
    for style, scored in neighbors.items():
        # Sort by score desc; tie-break on the neighbor name for a
        # deterministic order (mirrors BeerSimilarity's rank tie-break).
        scored.sort(key=lambda item: (-item[0], item[1]))
        for score, other_style in scored[:TOP_N]:
            rows.append(StyleSimilarity(style=style, similar_style=other_style, score=score))

    return rows, placeholder_styled_products, rescued_via_untappd


def refresh_style_similarity() -> dict:
    """
    Rebuild StyleSimilarity from scratch.

    Computed fully in memory first, then swapped in atomically
    (delete-all + bulk_create inside one transaction), same idiom as
    services/similarity.py:refresh_similarity — the table is small
    (styles x TOP_N rows), so a full rebuild is simpler and safer than
    diffing.
    """
    from recommendations.models import StyleSimilarity

    rows, placeholder_styled_products, rescued_via_untappd = compute_style_similarity_rows()

    with transaction.atomic():
        StyleSimilarity.objects.all().delete()
        if rows:
            StyleSimilarity.objects.bulk_create(rows)

    stats = {
        "styles_profiled": len({r.style for r in rows}),
        "rows_created": len(rows),
        "placeholder_styled_products": placeholder_styled_products,
        "rescued_via_untappd": rescued_via_untappd,
    }
    logger.info("refresh_style_similarity: %s", stats)
    return stats
