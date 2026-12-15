"""
Shared placeholder/taxonomy helpers for the learning pipeline (stage 2.5+).

PLACEHOLDER_VALUES is the single source of truth for "this Shopify field
has no real data" — today only style-level logic uses it (see
effective_style() below and services/style_similarity.py), but brewery
(`merk`/vendor) and country placeholders are explicitly OUT of scope for
stage 2.5. The constant lives here, importable, so a later brewery/country
similarity stage (stage 3+) can reuse the same definition instead of
re-inventing it.
"""

PLACEHOLDER_VALUES = {"", "overig", "onbekend"}


def is_placeholder(value: str) -> bool:
    """
    Case-insensitive membership check against PLACEHOLDER_VALUES.
    None/blank/whitespace-only all count as placeholder too.
    """
    return (value or "").strip().lower() in PLACEHOLDER_VALUES


def parse_untappd_family(untappd_style: str):
    """
    Parse the FAMILY out of a structured Untappd style string, e.g.
    "IPA - New England" -> "IPA", "Stout - Imperial" -> "Stout".

    Returns None for blank input, or when there's nothing before the
    " - " separator (an untappd_style that doesn't follow the
    "Family - Subfamily" convention at all).
    """
    if not untappd_style:
        return None
    family = untappd_style.split(" - ")[0].strip()
    return family or None


def effective_style(beer):
    """
    The ONE style to use for style-level logic (StyleSimilarity profiles,
    services/style_similarity.py; the affinity-smoothing lookup key,
    services/recommendation_engine.py).

    It's the beer's shop `style` field UNLESS that value is a placeholder
    (PLACEHOLDER_VALUES), in which case it's the parsed Untappd FAMILY
    (see parse_untappd_family) when one is available — "rescuing" a
    beer whose own `style` metafield is empty/junk but whose Untappd data
    still tells us roughly what it is. Returns None when neither source
    gives a usable style: that beer contributes to no style profile and
    gets no row/column in StyleSimilarity.
    """
    style = (beer.style or "").strip()
    if not is_placeholder(style):
        return style
    return parse_untappd_family(beer.untappd_style)
