"""
Global like-model (stage 3 of the learning pipeline): one logistic
regression predicting P(like) for a (user-context, beer) pair, trained
nightly from SwipeSignal. Coefficients live in the DATABASE (ModelSnapshot)
so a fresh deploy never loses a trained model.

This module is the SINGLE source of truth for the feature vector — both
`train_like_model()` (nightly cron, see management/commands/train_like_model.py)
and `RecommendationEngine._score_model` (recommendation_engine.py) call the
SAME functions here (`beer_content_features`, `laplace_rate`,
`price_delta_features`, `score_vector`, `sigmoid`) so the two paths can
never drift apart.

Dependency: numpy (NOT scikit-learn — see requirements.txt). Plain batch
gradient descent with L2, ~100-200 iterations over a few thousand rows is
trivial; it avoids dragging scipy/joblib/threadpoolctl into the dokku
build for a training job this small. Inference never touches numpy: once
trained, coefficients are plain Python floats and `score_vector`/`sigmoid`
are pure-Python dict lookups + a dot product (~40 floats).

Feature vector (see `feature_names` for the canonical order):

BEER CONTENT (shared, beer-only — no user involved):
  - abv_z / abv_missing          z-scored abv (catalog-wide), 0+flag if null
  - price_log_z / price_missing  z-scored log1p(price), 0+flag if null
  - rating_z / rating_missing    z-scored untappd_rating, 0+flag if null
  - rating_count_log_z           z-scored log1p(untappd_rating_count); a
                                  missing count is treated as 0 (no
                                  ratings), not as "unknown" — log1p(0)=0
                                  is already the right neutral value, so no
                                  separate missing flag is needed here.
  - barrel_aged                  1.0 unless rijpingsmethode is a
                                  PLACEHOLDER value (taxonomy.is_placeholder)
  - vintage                      1.0 iff `year` is set
  - style:<name> (top 15 by catalog count, via taxonomy.effective_style)
    + style:other (non-placeholder style outside the top 15)
    + style:unknown (placeholder style — taxonomy hard rule: a placeholder
      NEVER becomes "other", always "unknown")
  - country:<name> (top 8 by catalog count) + country:other + country:unknown
    (placeholder country -> unknown, same rule as style)

USER CONTEXT (depends on who's looking):
  - user_style_like_rate    Laplace-smoothed like-rate for the candidate's
                             effective_style
  - user_overall_like_rate  Laplace-smoothed like-rate across ALL the
                             user's swipes
  - user_swipe_count_log    log1p(number of prior swipes)
  - price_delta_z / price_delta_missing
                             (candidate price - user's liked-price median),
                             clipped to a few catalog price-stds and scaled;
                             0+flag when there's no liked-price history
  - source_member            1.0 for a member, 0.0 for a guest

TRAIN vs INFERENCE for user-context (deliberate, see PO sign-off):
  - Training computes `user_style_like_rate`/`user_overall_like_rate`
    LEAVE-ONE-OUT from persisted SwipeSignal history, keyed by the swiped
    beer's effective_style (fine-grained — matches the style one-hot).
  - Inference reuses RecommendationEngine's ALREADY-RESOLVED per-request
    feedback state (`liked_ids`/`disliked_ids` + `liked_style_counts`/
    `disliked_style_counts`, built by `_prepare_feedback` for the explicit-
    feedback scoring component) — a COARSER style_category grouping, not
    effective_style, and with NO leave-one-out (there's no "self" row to
    exclude when scoring a candidate beer that isn't itself a swipe). This
    keeps inference to zero extra queries, at the cost of a train/serve
    feature-definition mismatch on that one feature. Same reasoning for
    `price_delta`: the engine's feedback resolution never fetches liked
    beers' prices (only shopify_id + style_category), so at inference this
    is always the neutral (0, missing=1) — never a crash, per PO sign-off.
  - `source_member` is hardcoded 1.0 at inference: RecommendationEngine is
    only ever invoked for an identified Untappd/Shopify profile, never an
    anonymous Bierhoppen guest, so "guest" has no meaning in this context.
"""

import logging
import math
import random
from collections import defaultdict
from statistics import median

import numpy as np
from django.db import transaction
from django.db.models import Count, Max
from django.utils import timezone

from recommendations.services.taxonomy import effective_style, is_placeholder

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Feature vocabulary / shape
# ---------------------------------------------------------------------------

TOP_STYLES = 15
TOP_COUNTRIES = 8

BASE_NUMERIC_FEATURES = [
    "abv_z", "abv_missing",
    "price_log_z", "price_missing",
    "rating_z", "rating_missing",
    "rating_count_log_z",
    "barrel_aged",
    "vintage",
]

CONTEXT_FEATURES = [
    "user_style_like_rate",
    "user_overall_like_rate",
    "user_swipe_count_log",
    "price_delta_z",
    "price_delta_missing",
    "source_member",
]

# ---------------------------------------------------------------------------
# Training hyperparameters / gates
# ---------------------------------------------------------------------------

SEED = 42
EVAL_FRACTION = 0.2
L2_LAMBDA = 0.01
LEARNING_RATE = 0.5
ITERATIONS = 200

MIN_N_TRAIN = 300
MIN_AUC = 0.60

MIN_ORDERLINES_FOR_PURCHASE_EVAL = 5
TOP_FRACTION_FOR_PURCHASE_EVAL = 0.2

# Module-level cache for the active snapshot (see get_active_snapshot_cached):
# shared across every RecommendationEngine instance in this worker process,
# so a busy worker queries ModelSnapshot at most once per TTL window rather
# than once per request.
SNAPSHOT_CACHE_TTL_SECONDS = 15 * 60
_SNAPSHOT_CACHE = {"snapshot": None, "loaded_at": None}


def reset_snapshot_cache():
    """Test hook: clear the module-level snapshot cache."""
    _SNAPSHOT_CACHE["snapshot"] = None
    _SNAPSHOT_CACHE["loaded_at"] = None


def get_active_snapshot_cached():
    """
    Return the active ModelSnapshot, refreshed at most every
    SNAPSHOT_CACHE_TTL_SECONDS. None when no snapshot is active — callers
    (RecommendationEngine._score_model) must treat that as "component off".
    """
    from recommendations.models import ModelSnapshot

    now = timezone.now()
    loaded_at = _SNAPSHOT_CACHE["loaded_at"]
    if loaded_at is not None and (now - loaded_at).total_seconds() < SNAPSHOT_CACHE_TTL_SECONDS:
        return _SNAPSHOT_CACHE["snapshot"]

    snapshot = ModelSnapshot.objects.filter(active=True).order_by("-version").first()
    _SNAPSHOT_CACHE["snapshot"] = snapshot
    _SNAPSHOT_CACHE["loaded_at"] = now
    return snapshot


# ---------------------------------------------------------------------------
# Small numeric helpers (pure, no DB) — shared by training and inference
# ---------------------------------------------------------------------------

def laplace_rate(likes, dislikes, alpha=1.0) -> float:
    """Laplace-smoothed like ratio, centered on 0.5 with zero observations."""
    return (likes + alpha) / (likes + dislikes + 2 * alpha)


def sigmoid(z: float) -> float:
    """Numerically stable logistic sigmoid, pure Python (no numpy)."""
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    ez = math.exp(z)
    return ez / (1.0 + ez)


def score_vector(features: dict, coefficients: dict) -> float:
    """
    w·x + intercept as a sparse dict dot product. Both `features` (a
    one-hot bucket not "on" simply isn't a key) and `coefficients` (a
    feature with no learned weight defaults to 0) are treated as sparse,
    so this is a handful of dict lookups, not a 40-element vector walk.
    """
    total = coefficients.get("intercept", 0.0)
    for name, value in features.items():
        if value:
            total += coefficients.get(name, 0.0) * value
    return total


def price_delta_features(candidate_price, liked_prices, price_std) -> dict:
    """
    (candidate_price - median(liked_prices)), clipped to a few catalog
    price-stds and scaled by that std. Neutral (0, missing=1) when either
    side is unavailable — never a crash.
    """
    if candidate_price is None or not liked_prices:
        return {"price_delta_z": 0.0, "price_delta_missing": 1.0}

    delta = float(candidate_price) - median(liked_prices)
    if price_std:
        bound = 3 * price_std
        clipped = max(-bound, min(bound, delta))
        scaled = clipped / price_std
    else:
        scaled = delta
    return {"price_delta_z": scaled, "price_delta_missing": 0.0}


def feature_names(spec: dict) -> list:
    """Canonical, ordered feature list for a given trained feature_spec."""
    names = list(BASE_NUMERIC_FEATURES)
    names += [f"style:{s}" for s in spec["style_vocab"]] + ["style:other", "style:unknown"]
    names += [f"country:{c}" for c in spec["country_vocab"]] + ["country:other", "country:unknown"]
    names += list(CONTEXT_FEATURES)
    return names


def _zscore(value, mean, std) -> float:
    return (value - mean) / std if std else 0.0


def beer_content_features(beer, spec: dict) -> dict:
    """
    Pure content features for ONE beer, independent of any user. Shared by
    training (one call per SwipeSignal row's beer) and inference (one call
    per candidate beer). `spec` supplies the vocab + normalization params
    computed once at training time (see build_feature_spec).
    """
    norm = spec["norm"]
    feats = {}

    if beer.abv is not None:
        feats["abv_z"] = _zscore(beer.abv, norm["abv"]["mean"], norm["abv"]["std"])
        feats["abv_missing"] = 0.0
    else:
        feats["abv_z"] = 0.0
        feats["abv_missing"] = 1.0

    if beer.price is not None:
        log_price = math.log1p(float(beer.price))
        feats["price_log_z"] = _zscore(log_price, norm["price_log"]["mean"], norm["price_log"]["std"])
        feats["price_missing"] = 0.0
    else:
        feats["price_log_z"] = 0.0
        feats["price_missing"] = 1.0

    if beer.untappd_rating is not None:
        feats["rating_z"] = _zscore(beer.untappd_rating, norm["rating"]["mean"], norm["rating"]["std"])
        feats["rating_missing"] = 0.0
    else:
        feats["rating_z"] = 0.0
        feats["rating_missing"] = 1.0

    rating_count = beer.untappd_rating_count or 0
    feats["rating_count_log_z"] = _zscore(
        math.log1p(rating_count), norm["rating_count_log"]["mean"], norm["rating_count_log"]["std"]
    )

    feats["barrel_aged"] = 0.0 if is_placeholder(beer.rijpingsmethode) else 1.0
    feats["vintage"] = 1.0 if beer.year else 0.0

    style = effective_style(beer)
    if style is None:
        feats["style:unknown"] = 1.0
    elif style in spec["style_vocab"]:
        feats[f"style:{style}"] = 1.0
    else:
        feats["style:other"] = 1.0

    if is_placeholder(beer.country):
        feats["country:unknown"] = 1.0
    else:
        country = (beer.country or "").strip()
        if country in spec["country_vocab"]:
            feats[f"country:{country}"] = 1.0
        else:
            feats["country:other"] = 1.0

    return feats


# ---------------------------------------------------------------------------
# Feature spec (vocab + normalization), computed once per training run
# ---------------------------------------------------------------------------

def _mean_std(values) -> tuple:
    if not values:
        return 0.0, 1.0
    m = sum(values) / len(values)
    var = sum((v - m) ** 2 for v in values) / len(values)
    s = math.sqrt(var)
    return m, (s if s > 0 else 1.0)


def build_feature_spec() -> dict:
    """
    Compute the style/country vocab + z-score normalization params from
    the ACTIVE catalog (same "active beers" discipline as
    services/style_similarity.py). Called once per training run and
    stored verbatim on the ModelSnapshot so inference reproduces an
    IDENTICAL feature vector for any beer, whether or not it was ever
    swiped on.
    """
    from recommendations.models import Beer

    beers = list(Beer.objects.filter(is_active=True).only(
        "shopify_id", "style", "untappd_style", "country", "abv", "price",
        "untappd_rating", "untappd_rating_count", "rijpingsmethode", "year",
    ))

    style_counts = defaultdict(int)
    country_counts = defaultdict(int)
    abv_values, price_log_values, price_raw_values = [], [], []
    rating_values, rating_count_log_values = [], []

    for beer in beers:
        style = effective_style(beer)
        if style:
            style_counts[style] += 1
        if not is_placeholder(beer.country):
            country_counts[(beer.country or "").strip()] += 1
        if beer.abv is not None:
            abv_values.append(beer.abv)
        if beer.price is not None:
            price = float(beer.price)
            price_log_values.append(math.log1p(price))
            price_raw_values.append(price)
        if beer.untappd_rating is not None:
            rating_values.append(beer.untappd_rating)
        rating_count_log_values.append(math.log1p(beer.untappd_rating_count or 0))

    style_vocab = [
        s for s, _ in sorted(style_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_STYLES]
    ]
    country_vocab = [
        c for c, _ in sorted(country_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_COUNTRIES]
    ]

    abv_mean, abv_std = _mean_std(abv_values)
    price_log_mean, price_log_std = _mean_std(price_log_values)
    price_raw_mean, price_raw_std = _mean_std(price_raw_values)
    rating_mean, rating_std = _mean_std(rating_values)
    rc_mean, rc_std = _mean_std(rating_count_log_values)

    return {
        "style_vocab": style_vocab,
        "country_vocab": country_vocab,
        "norm": {
            "abv": {"mean": abv_mean, "std": abv_std},
            "price_log": {"mean": price_log_mean, "std": price_log_std},
            # Raw (non-log) price mean/std, used only to scale price_delta
            # (see price_delta_features) — distinct from price_log above,
            # which is the beer-content price FEATURE's own normalization.
            "price_raw": {"mean": price_raw_mean, "std": price_raw_std},
            "rating": {"mean": rating_mean, "std": rating_std},
            "rating_count_log": {"mean": rc_mean, "std": rc_std},
        },
    }


# ---------------------------------------------------------------------------
# Leave-one-out user-context aggregation (training only)
# ---------------------------------------------------------------------------

def build_user_aggregates(rows) -> dict:
    """
    Pass 1 over training rows: accumulate, per user, likes/dislikes PER
    STYLE, likes/dislikes OVERALL, total swipe count, and the prices of
    beers the user liked. `training_row_context` (pass 2) subtracts each
    row's own contribution back out for a leave-one-out estimate.

    Each row is a dict: {user_key, style, verdict, price} — `style` is the
    swiped beer's effective_style (may be None), `price` is that row's own
    recorded swipe price (float or None), used only to build the liked-
    price HISTORY (see module docstring: the row's own price_delta instead
    compares the CANDIDATE beer's current catalog price against that
    history, for train/serve consistency with inference).
    """
    user_style_counts = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    user_overall_counts = defaultdict(lambda: [0, 0])
    user_total_swipes = defaultdict(int)
    user_liked_prices = defaultdict(list)

    for row in rows:
        user_key = row["user_key"]
        idx = 0 if row["verdict"] == "like" else 1
        user_style_counts[user_key][row["style"]][idx] += 1
        user_overall_counts[user_key][idx] += 1
        user_total_swipes[user_key] += 1
        if row["verdict"] == "like" and row.get("price") is not None:
            user_liked_prices[user_key].append(float(row["price"]))

    return {
        "style_counts": user_style_counts,
        "overall_counts": user_overall_counts,
        "total_swipes": user_total_swipes,
        "liked_prices": user_liked_prices,
    }


def training_row_context(row, beer_price, price_std, aggregates) -> dict:
    """
    Leave-one-out user-context features for ONE training row, by
    subtracting that row's own contribution from the aggregates
    `build_user_aggregates` accumulated over ALL rows — a row never gets
    credit for its own verdict.

    `beer_price` is the swiped beer's CURRENT catalog price (used for this
    row's own side of price_delta — see module docstring for why this
    differs from the liked-price HISTORY, which uses each row's own
    recorded swipe price).
    """
    user_key = row["user_key"]
    is_like = row["verdict"] == "like"

    style_bucket = aggregates["style_counts"][user_key][row["style"]]
    likes_s = style_bucket[0] - (1 if is_like else 0)
    dislikes_s = style_bucket[1] - (0 if is_like else 1)

    overall_bucket = aggregates["overall_counts"][user_key]
    likes_o = overall_bucket[0] - (1 if is_like else 0)
    dislikes_o = overall_bucket[1] - (0 if is_like else 1)

    total_prior = aggregates["total_swipes"][user_key] - 1

    liked_prices = aggregates["liked_prices"][user_key]
    if is_like and row.get("price") is not None:
        prices_loo = list(liked_prices)
        price_val = float(row["price"])
        if price_val in prices_loo:
            prices_loo.remove(price_val)
    else:
        prices_loo = liked_prices

    context = {
        "user_style_like_rate": laplace_rate(likes_s, dislikes_s),
        "user_overall_like_rate": laplace_rate(likes_o, dislikes_o),
        "user_swipe_count_log": math.log1p(max(total_prior, 0)),
        "source_member": 1.0 if row.get("source") == "member" else 0.0,
    }
    context.update(price_delta_features(beer_price, prices_loo, price_std))
    return context


# ---------------------------------------------------------------------------
# AUC (rank-based Mann-Whitney U — no numpy/sklearn needed)
# ---------------------------------------------------------------------------

def compute_auc(y_true, y_score):
    """
    Rank-based AUC: the probability a random positive outranks a random
    negative, computed via the Mann-Whitney U statistic (ties get the
    average rank of their group). None when the eval set has only one
    class — AUC is undefined without both.
    """
    pairs = sorted(zip(y_score, y_true), key=lambda p: p[0])
    n = len(pairs)
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and pairs[j + 1][0] == pairs[i][0]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1  # 1-indexed
        for k in range(i, j + 1):
            ranks[k] = avg_rank
        i = j + 1

    n_pos = sum(1 for _, label in pairs if label == 1)
    n_neg = n - n_pos
    if n_pos == 0 or n_neg == 0:
        return None

    sum_ranks_pos = sum(rank for rank, (_, label) in zip(ranks, pairs) if label == 1)
    return (sum_ranks_pos - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


# ---------------------------------------------------------------------------
# Logistic regression (plain numpy batch gradient descent, L2)
# ---------------------------------------------------------------------------

def design_matrix(rows_features, names) -> np.ndarray:
    n = len(rows_features)
    X = np.zeros((n, len(names)))
    for i, feats in enumerate(rows_features):
        for j, name in enumerate(names):
            v = feats.get(name)
            if v:
                X[i, j] = v
    return X


def fit_logistic_regression(X, y, l2=L2_LAMBDA, learning_rate=LEARNING_RATE, iterations=ITERATIONS):
    """Batch gradient descent with L2 regularization. Deterministic (no sampling)."""
    n, d = X.shape
    weights = np.zeros(d)
    bias = 0.0
    for _ in range(iterations):
        z = np.clip(X.dot(weights) + bias, -30, 30)
        preds = 1.0 / (1.0 + np.exp(-z))
        error = preds - y
        grad_w = X.T.dot(error) / n + l2 * weights
        grad_b = error.mean()
        weights -= learning_rate * grad_w
        bias -= learning_rate * grad_b
    return weights, bias


# ---------------------------------------------------------------------------
# Dual-signal purchase evaluation
# ---------------------------------------------------------------------------

def evaluate_purchase_hit_rate(eval_user_keys, coefficients, spec, aggregates):
    """
    For eval-split users who (a) logged a swipe with a non-empty
    customer_key and (b) have at least MIN_ORDERLINES_FOR_PURCHASE_EVAL
    OrderLine rows under that customer_key: score every ACTIVE beer with
    the model using that user's own context, and measure what fraction of
    their actually-purchased products land in the top
    TOP_FRACTION_FOR_PURCHASE_EVAL of that ranking.

    Best-effort: returns (None, 0) when nothing qualifies, never raises.
    """
    from recommendations.models import SwipeSignal, OrderLine, Beer

    if not eval_user_keys:
        return None, 0

    customer_keys = dict(
        SwipeSignal.objects.filter(user_key__in=eval_user_keys)
        .exclude(customer_key="")
        .values_list("user_key", "customer_key")
    )
    if not customer_keys:
        return None, 0

    candidate_customer_keys = set(customer_keys.values())
    order_counts = (
        OrderLine.objects.filter(customer_key__in=candidate_customer_keys)
        .values("customer_key")
        .annotate(n=Count("id"))
    )
    qualifying_customer_keys = {
        row["customer_key"] for row in order_counts
        if row["n"] >= MIN_ORDERLINES_FOR_PURCHASE_EVAL
    }
    qualifying_users = {
        user_key: ck for user_key, ck in customer_keys.items()
        if ck in qualifying_customer_keys
    }
    if not qualifying_users:
        return None, 0

    active_beers = list(Beer.objects.filter(is_active=True))
    if not active_beers:
        return None, 0

    active_ids = {b.shopify_id for b in active_beers}
    top_count = max(1, round(len(active_beers) * TOP_FRACTION_FOR_PURCHASE_EVAL))
    price_std = spec.get("norm", {}).get("price_raw", {}).get("std") or 1.0

    beer_feats_cache = {b.shopify_id: beer_content_features(b, spec) for b in active_beers}

    purchases_by_customer = defaultdict(set)
    for ck, pid in OrderLine.objects.filter(
        customer_key__in=qualifying_customer_keys
    ).values_list("customer_key", "shopify_product_id"):
        purchases_by_customer[ck].add(pid)

    style_counts = aggregates["style_counts"]
    overall_counts = aggregates["overall_counts"]
    total_swipes = aggregates["total_swipes"]
    liked_prices = aggregates["liked_prices"]

    hit_fractions = []
    for user_key, customer_key in qualifying_users.items():
        user_style_counts = style_counts.get(user_key, {})
        likes_o, dislikes_o = overall_counts.get(user_key, [0, 0])
        total = total_swipes.get(user_key, 0)
        prices = liked_prices.get(user_key, [])

        base_context = {
            "user_overall_like_rate": laplace_rate(likes_o, dislikes_o),
            "user_swipe_count_log": math.log1p(total),
            "source_member": 1.0,
        }

        scored = []
        for beer in active_beers:
            style = effective_style(beer)
            likes_s, dislikes_s = user_style_counts.get(style, [0, 0])
            context = dict(base_context)
            context["user_style_like_rate"] = laplace_rate(likes_s, dislikes_s)
            context.update(price_delta_features(beer.price, prices, price_std))

            features = {**beer_feats_cache[beer.shopify_id], **context}
            scored.append((score_vector(features, coefficients), beer.shopify_id))

        scored.sort(key=lambda t: -t[0])
        top_ids = {pid for _, pid in scored[:top_count]}

        purchased = purchases_by_customer.get(customer_key, set()) & active_ids
        if not purchased:
            continue
        hit_fractions.append(len(purchased & top_ids) / len(purchased))

    if not hit_fractions:
        return None, 0
    return sum(hit_fractions) / len(hit_fractions), len(hit_fractions)


# ---------------------------------------------------------------------------
# Training entry point
# ---------------------------------------------------------------------------

def train_like_model(seed=SEED) -> dict:
    """
    (Re)train the global like-model from SwipeSignal and, if it clears the
    quality gates (n_train >= MIN_N_TRAIN and auc >= MIN_AUC), activate it
    (deactivating the previous active snapshot in the same transaction).
    A snapshot that fails the gates is still saved (active=False) with its
    metrics visible in the admin; the previously active snapshot (if any)
    keeps serving untouched. Always logs the outcome loudly.
    """
    from recommendations.models import SwipeSignal, Beer, ModelSnapshot

    # TODO(exposure-bias): SwipeSignal.boosted marks merchant-pushed
    # DeckBoost cards (loyalty app feature). Boosted servings get biased
    # exposure, so once there's enough boosted data this training-data
    # assembly should correct for it (e.g. downweight/exclude boosted rows
    # or add it as a feature). Deliberately NOT used yet — not fetched below.
    swipe_rows = list(
        SwipeSignal.objects.filter(verdict__in=["like", "dislike"])
        .values("user_key", "shopify_id", "customer_key", "verdict", "price", "source")
    )
    if not swipe_rows:
        logger.warning("train_like_model: no like/dislike SwipeSignal rows; skipping")
        return {"trained": False, "reason": "no_signal_rows"}

    shopify_ids = {r["shopify_id"] for r in swipe_rows}
    beers_by_id = {b.shopify_id: b for b in Beer.objects.filter(shopify_id__in=shopify_ids)}
    swipe_rows = [r for r in swipe_rows if r["shopify_id"] in beers_by_id]
    if not swipe_rows:
        logger.warning("train_like_model: no SwipeSignal rows matched a known Beer; skipping")
        return {"trained": False, "reason": "no_matching_beers"}

    spec = build_feature_spec()
    price_std = spec["norm"]["price_raw"]["std"]

    context_rows = [
        {
            "user_key": r["user_key"],
            "style": effective_style(beers_by_id[r["shopify_id"]]),
            "verdict": r["verdict"],
            "price": float(r["price"]) if r["price"] is not None else None,
            "source": r["source"],
        }
        for r in swipe_rows
    ]
    aggregates = build_user_aggregates(context_rows)

    feature_rows = []  # (user_key, features dict, label, customer_key)
    for swipe_row, context_row in zip(swipe_rows, context_rows):
        beer = beers_by_id[swipe_row["shopify_id"]]
        context = training_row_context(context_row, beer.price, price_std, aggregates)
        features = {**beer_content_features(beer, spec), **context}
        label = 1.0 if swipe_row["verdict"] == "like" else 0.0
        feature_rows.append((swipe_row["user_key"], features, label))

    # Deterministic user-level split — a user's rows never straddle train/eval.
    # max(1, ...) guarantees a non-empty eval split whenever there's more
    # than one distinct user (so AUC is computable); a single-user corpus
    # has no eval split at all (auc stays None, the gate simply can't pass).
    distinct_users = sorted({u for u, _, _ in feature_rows})
    shuffled = distinct_users[:]
    random.Random(seed).shuffle(shuffled)
    n_eval = max(1, round(len(shuffled) * EVAL_FRACTION)) if len(shuffled) > 1 else 0
    eval_users = set(shuffled[:n_eval])
    train_users = set(shuffled[n_eval:])

    names = feature_names(spec)
    train_rows = [(f, l) for u, f, l in feature_rows if u in train_users]
    eval_rows = [(f, l) for u, f, l in feature_rows if u in eval_users]

    n_train = len(train_rows)
    if n_train == 0:
        logger.warning("train_like_model: empty train split; skipping")
        return {"trained": False, "reason": "empty_train_split"}

    X_train = design_matrix([f for f, _ in train_rows], names)
    y_train = np.array([l for _, l in train_rows], dtype=float)
    weights, bias = fit_logistic_regression(X_train, y_train)

    coefficients = {name: float(w) for name, w in zip(names, weights)}
    coefficients["intercept"] = float(bias)

    if eval_rows:
        X_eval = design_matrix([f for f, _ in eval_rows], names)
        y_eval = np.array([l for _, l in eval_rows], dtype=float)
        z_eval = np.clip(X_eval.dot(weights) + bias, -30, 30)
        preds = 1.0 / (1.0 + np.exp(-z_eval))
        auc = compute_auc(list(y_eval), list(preds))
        accuracy = float(np.mean((preds >= 0.5).astype(float) == y_eval))
        like_rate = float(np.mean(y_eval))
    else:
        auc = accuracy = like_rate = None

    purchase_hit_rate, n_eval_users = evaluate_purchase_hit_rate(
        eval_users, coefficients, spec, aggregates
    )

    metrics = {
        "auc": auc,
        "accuracy": accuracy,
        "like_rate": like_rate,
        "purchase_hit_rate": purchase_hit_rate,
        "n_eval_users": n_eval_users,
    }

    version = (ModelSnapshot.objects.aggregate(Max("version"))["version__max"] or 0) + 1
    passes_gates = n_train >= MIN_N_TRAIN and auc is not None and auc >= MIN_AUC

    with transaction.atomic():
        if passes_gates:
            ModelSnapshot.objects.filter(active=True).update(active=False)
        ModelSnapshot.objects.create(
            version=version,
            n_train=n_train,
            metrics=metrics,
            coefficients=coefficients,
            feature_spec=spec,
            active=passes_gates,
        )

    if passes_gates:
        logger.info(
            "train_like_model: snapshot v%s ACTIVATED (n_train=%s, auc=%.3f)",
            version, n_train, auc,
        )
    else:
        logger.warning(
            "train_like_model: snapshot v%s stayed INACTIVE (n_train=%s, auc=%s) "
            "-- gates require n_train>=%s and auc>=%s",
            version, n_train, auc, MIN_N_TRAIN, MIN_AUC,
        )

    return {
        "trained": True,
        "version": version,
        "active": passes_gates,
        "n_train": n_train,
        "metrics": metrics,
        "coefficients": coefficients,
    }
