"""
Personalized sixpack generator.

Builds a 1-10 beer pack (default 6) from a user's taste profile with slot
roles (safe / adjacent / wildcard), brand diversity and a budget target.
Stateless: re-spins send locked slots + already-seen ids back in.

Guests (no Untappd/Shopify profile) are supported too: pass a minimal
profile (`{"profile_type": "guest"}`) and swipe feedback — the engine
already tolerates an empty profile, and `_user_fine_styles()` falls back to
the liked beers' styles when there's no tried-beer history to seed
adjacency from.
"""

import logging
import random
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional

from django.db.models import Q, Count

from recommendations.models import Beer
from recommendations.services.recommendation_engine import RecommendationEngine
from recommendations.services.taxonomy import is_placeholder

logger = logging.getLogger(__name__)


class SixpackError(Exception):
    """Raised when a pack cannot be built (e.g. filters leave too few beers)."""


# Fine-grained style adjacency: lowercase keyword -> adjacent keywords.
# Matched as substrings against Beer.untappd_style.
ADJACENT_STYLES = {
    "imperial stout": ["pastry stout", "barleywine", "baltic porter"],
    "stout": ["porter", "imperial stout", "brown ale"],
    "porter": ["stout", "baltic porter", "schwarzbier"],
    "ipa": ["double ipa", "pale ale", "cold ipa", "black ipa"],
    "hazy": ["milkshake ipa", "new england"],
    "pale ale": ["ipa", "session ipa", "kolsch"],
    "tripel": ["belgian strong golden", "saison", "quadrupel"],
    "quadrupel": ["barleywine", "belgian strong dark", "dubbel"],
    "dubbel": ["quadrupel", "belgian strong dark", "brown ale"],
    "saison": ["farmhouse", "wild ale", "gueuze"],
    "sour": ["fruited sour", "gose", "berliner weisse", "wild ale"],
    "lambic": ["gueuze", "flanders", "wild ale"],
    "gueuze": ["lambic", "flanders", "wild ale"],
    "pilsner": ["helles", "kellerbier", "kolsch"],
    "lager": ["bock", "vienna lager", "altbier"],
    "witbier": ["hefeweizen", "saison"],
    "hefeweizen": ["witbier", "dunkelweizen", "weizenbock"],
    "barleywine": ["quadrupel", "old ale", "imperial stout"],
}

ROLE_SAFE = "safe"
ROLE_ADJACENT = "adjacent"
ROLE_WILDCARD = "wildcard"

# Safe/adjacent/wildcard weights at the original 6-beer pack size. Any pack
# size is derived from these ratios via largest-remainder rounding (see
# _role_plan below) so the 6-beer plans below stay the literal special case.
ROLE_PLAN_RATIOS = {
    "safe": (4, 1, 1),
    "balanced": (3, 2, 1),
    "adventurous": (3, 2, 1),
}

DEFAULT_PACK_SIZE = 6
VENDOR_CAP = 2
VENDOR_CAP_RELAXED = 3
# The store's Shopify vendor is the shop itself, not the brewery; the real
# brewery lives in the custom.merk metafield. Brands matching these names
# (or missing entirely) are exempt from the diversity cap.
SHOP_BRAND_NAMES = {"house of beers"}
MIN_RATING = 3.6
BUDGET_TOLERANCE = 0.10
MAX_SWAP_ITERATIONS = 24
ALCOHOL_FREE_CATEGORY = "Low/No Alcohol"


def _role_plan(adventurousness: str, count: int) -> list:
    """
    Largest-remainder rounding of the safe/adjacent/wildcard ratio to
    `count` slots. Ties favor safe, then adjacent, then wildcard (stable
    sort keeps their listed order on an exact tie), so a 1-beer pack always
    yields a single safe slot, matching the original 6-beer plans exactly
    at count=6.
    """
    weights = ROLE_PLAN_RATIOS.get(adventurousness, ROLE_PLAN_RATIOS["balanced"])
    roles = [ROLE_SAFE, ROLE_ADJACENT, ROLE_WILDCARD]
    total_weight = sum(weights)
    raw = [w * count / total_weight for w in weights]
    counts = [int(r) for r in raw]
    remainder = count - sum(counts)
    order = sorted(range(len(roles)), key=lambda i: raw[i] - counts[i], reverse=True)
    for i in range(remainder):
        counts[order[i % len(roles)]] += 1
    plan = []
    for role, n in zip(roles, counts):
        plan.extend([role] * n)
    return plan


@dataclass
class SixpackSlot:
    position: int
    role: str
    locked: bool
    beer: Beer
    reasons: list = field(default_factory=list)


def _brand_key(beer) -> Optional[str]:
    """
    Diversity key for the max-beers-per-brewery cap. None means "unknown or
    shop-branded" — those beers are never capped against each other.
    """
    brand = (getattr(beer, "merk", "") or "").strip() or (beer.vendor or "").strip()
    if not brand or brand.lower() in SHOP_BRAND_NAMES:
        return None
    return brand.lower()


def _volume_cl(inhoud: str) -> Optional[float]:
    """Parse an inhoud string like '33cl' / '750 ml' / '0,75L' to centiliters."""
    if not inhoud:
        return None
    match = re.search(r"(\d+(?:[.,]\d+)?)", inhoud)
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    lowered = inhoud.lower()
    if "ml" in lowered:
        return value / 10.0
    if "l" in lowered and "cl" not in lowered:
        return value * 100.0
    return value


class SixpackEngine(RecommendationEngine):
    """Builds personalized sixpacks on top of the recommendation scoring."""

    def build_pack(
        self,
        budget: float,
        count: int = DEFAULT_PACK_SIZE,
        adventurousness: str = "balanced",
        exclude_style_categories: list = None,
        include_alcohol_free: bool = False,
        max_abv: float = None,
        locked: list = None,
        exclude_ids: list = None,
    ) -> dict:
        budget = float(budget)
        count = int(count or DEFAULT_PACK_SIZE)
        exclude_style_categories = exclude_style_categories or []
        locked = locked or []
        exclude_ids = set(exclude_ids or [])
        locked_ids = {item["shopify_id"] for item in locked}
        adventurous = adventurousness == "adventurous"

        base_qs = self._base_queryset(
            exclude_style_categories, include_alcohol_free, max_abv,
            adventurous, exclude_ids | locked_ids,
        )

        locked_slots, roles_to_fill, vendor_counts, locked_value = (
            self._resolve_locked(locked, adventurousness, count)
        )

        n_fill = len(roles_to_fill)
        if n_fill == 0:
            slots = locked_slots
            total = locked_value
        else:
            avg = max((budget - locked_value) / n_fill, 1.0)
            price_band = (avg * 0.4, avg * 2.2)
            pools = self._build_pools(base_qs, price_band, adventurous)
            picked = self._select(
                locked_slots, roles_to_fill, pools, vendor_counts
            )
            total = sum(float(s.beer.price) for s in picked)
            total = self._fit_budget(picked, pools, budget, total)
            slots = picked

        if len(slots) < count:
            raise SixpackError(
                f"Only {len(slots)} of {count} slots could be filled "
                "with the current filters."
            )

        for position, slot in enumerate(slots):
            slot.position = position
            if not slot.locked:
                slot.reasons = self._build_reasons(slot, adventurous)

        total = round(sum(float(s.beer.price) for s in slots), 2)
        low = budget * (1 - BUDGET_TOLERANCE)
        high = budget * (1 + BUDGET_TOLERANCE)

        return {
            "profile_type": self.profile.get("profile_type", "untappd"),
            "slots": slots,
            "pack_value": Decimal(str(total)),
            "budget": Decimal(str(round(budget, 2))),
            "within_budget": low <= total <= high,
        }

    # ------------------------------------------------------------------
    # Query building

    def _base_queryset(self, exclude_style_categories, include_alcohol_free,
                       max_abv, adventurous, excluded_ids):
        qs = Beer.objects.filter(
            is_active=True,
            in_stock=True,
            price__isnull=False,
            price__gt=0,
            untappd_rating__isnull=False,
            untappd_rating__gte=MIN_RATING,
        )
        # Non-beer and sale-lot products: auction/fee types and the
        # WhatsApp-sale lots (date-prefixed or "Whatsapp sale ..." titles).
        qs = qs.exclude(product_type__in=["Auction", "Fee"])
        qs = qs.exclude(title__iregex=r"whatsapp")
        qs = qs.exclude(title__regex=r"^\d{1,2}-\d{1,2}-\d{4}")
        excluded_cats = set(exclude_style_categories)
        if not include_alcohol_free:
            excluded_cats.add(ALCOHOL_FREE_CATEGORY)
        qs = qs.exclude(style_category__in=excluded_cats)
        if max_abv is not None:
            qs = qs.filter(Q(abv__isnull=True) | Q(abv__lte=max_abv))
        if not adventurous:
            # Vintage bottles (notably old brew years) only in adventurous mode.
            qs = qs.exclude(year__isnull=False, year__lt=date.today().year - 1)
        # Explicitly disliked beers never enter any pool either.
        excluded_ids = set(excluded_ids or []) | self.disliked_ids
        if excluded_ids:
            qs = qs.exclude(shopify_id__in=excluded_ids)
        return qs

    def _resolve_locked(self, locked, adventurousness, count):
        locked_slots = []
        roles_remaining = _role_plan(adventurousness, count)
        vendor_counts = {}
        locked_value = 0.0

        for item in locked:
            beer = Beer.objects.filter(
                shopify_id=item["shopify_id"], is_active=True, in_stock=True,
            ).first()
            if beer is None or beer.price is None:
                # Unavailable locked beer: silently drop; its role re-fills.
                continue
            role = item.get("role", ROLE_SAFE)
            if role in roles_remaining:
                roles_remaining.remove(role)
            elif roles_remaining:
                roles_remaining.pop()
            locked_slots.append(
                SixpackSlot(position=0, role=role, locked=True, beer=beer)
            )
            brand = _brand_key(beer)
            if brand:
                vendor_counts[brand] = vendor_counts.get(brand, 0) + 1
            locked_value += float(beer.price)

        return locked_slots, roles_remaining, vendor_counts, locked_value

    # ------------------------------------------------------------------
    # Candidate pools

    def _top_styles(self, base_qs):
        top = [
            s for s in self.preferred_styles.keys()
            if s and s not in (ALCOHOL_FREE_CATEGORY,)
        ][:3]
        if top:
            return top
        # Cold profile: most represented in-stock categories with good beers.
        rows = (
            base_qs.filter(untappd_rating__gte=4.0)
            .exclude(style_category="")
            .values("style_category")
            .annotate(n=Count("id"))
            .order_by("-n")[:3]
        )
        return [r["style_category"] for r in rows]

    def _user_fine_styles(self) -> set:
        """
        Lowercase untappd_style values of beers the user has tried. Guests
        have no tried-beer history at all — fall back to the styles of
        beers they swiped "liked" on, so the adjacent pool isn't empty.
        """
        source_ids = [
            str(tb["shopify_id"]) for tb in self.tried_beers if tb.get("shopify_id")
        ]
        if not source_ids and self.liked_ids:
            source_ids = list(self.liked_ids)
        fine = set()
        if source_ids:
            for value in Beer.objects.filter(
                shopify_id__in=source_ids
            ).exclude(untappd_style="").values_list("untappd_style", flat=True):
                fine.add(value.lower())
        return fine

    def _user_raw_styles(self) -> set:
        """
        Non-placeholder raw `Beer.style` values of beers the user has
        tried (or, for guests with no tried-beer history, liked) — the
        SAME source selection as _user_fine_styles() above, but at the
        granularity StyleSimilarity is actually keyed at (Beer.style /
        effective_style) rather than the finer untappd_style.
        """
        source_ids = [
            str(tb["shopify_id"]) for tb in self.tried_beers if tb.get("shopify_id")
        ]
        if not source_ids and self.liked_ids:
            source_ids = list(self.liked_ids)
        if not source_ids:
            return set()
        styles = set()
        for value in Beer.objects.filter(shopify_id__in=source_ids).values_list(
            "style", flat=True
        ):
            if value and not is_placeholder(value):
                styles.add(value)
        return styles

    def _style_similarity_adjacent(self, priced, fine_styles) -> list:
        """
        Data-driven ADJACENT pool from StyleSimilarity (stage 2.5),
        PREFERRED over the hand-made ADJACENT_STYLES keyword map in
        _build_pools below — that map stays as the FALLBACK for when the
        matrix has nothing usable (cold/empty table, or every style the
        user has tried was a placeholder).

        Looks up neighbors of the raw `style` values of beers the user
        has tried/liked (reusing the base class's cached
        `_style_similarity_map` — no extra query beyond the one lookup
        of the user's own styles), picks the best-scoring neighbor style
        per candidate, and scores/caps the resulting pool exactly like
        the keyword-based path does. Returns [] when there's nothing to
        work with, which triggers the fallback.
        """
        user_styles = self._user_raw_styles()
        if not user_styles:
            return []

        # candidate similar_style -> (best score, user style it came from)
        best_source = {}
        for style in user_styles:
            for similar_style, score in self._style_similarity_map.get(style, []):
                if similar_style in user_styles:
                    continue  # already a style they know, not an adjacency pick
                if score > best_source.get(similar_style, (0.0, None))[0]:
                    best_source[similar_style] = (score, style)

        if not best_source:
            return []

        q = Q()
        for similar_style in best_source:
            q |= Q(style=similar_style)
        candidates = priced.filter(q)[:300]
        pool = self._score_pool(candidates, 60)

        adjacent = []
        for rec in pool:
            candidate_fine = rec.beer.untappd_style.lower()
            if candidate_fine and candidate_fine in fine_styles:
                continue
            _, source_style = best_source.get(rec.beer.style, (0.0, None))
            rec._adjacent_from = source_style
            adjacent.append(rec)
        return adjacent[:30]

    def _score_pool(self, queryset, limit):
        scored = []
        for beer in queryset:
            rec = self.score_beer(beer)
            if rec.is_tried:
                continue
            scored.append(rec)
        scored.sort(key=lambda r: r.score, reverse=True)
        return scored[:limit]

    def _build_pools(self, base_qs, price_band, adventurous):
        low, high = price_band
        priced = base_qs.filter(price__gte=low, price__lte=high)
        top_styles = self._top_styles(base_qs)
        fine_styles = self._user_fine_styles()

        # SAFE: user's top style categories.
        safe = self._score_pool(
            priced.filter(style_category__in=top_styles)[:300], 40
        )

        # ADJACENT: fine styles bordering what the user drinks. Prefer the
        # data-driven StyleSimilarity neighbors (stage 2.5); the hand-made
        # ADJACENT_STYLES keyword map below is the FALLBACK for when the
        # matrix has nothing usable yet — fine-style/untappd-family
        # adjacency via that map still applies unchanged in that case.
        adjacent = self._style_similarity_adjacent(priced, fine_styles)

        if not adjacent:
            targets = set()
            matched_from = {}  # target keyword -> user keyword it came from
            for keyword, adjacents in ADJACENT_STYLES.items():
                if any(keyword in fs for fs in fine_styles):
                    for adj in adjacents:
                        targets.add(adj)
                        matched_from.setdefault(adj, keyword)
                    if adventurous:
                        # One hop further: adjacents of the adjacents.
                        for adj in adjacents:
                            for extra in ADJACENT_STYLES.get(adj, []):
                                targets.add(extra)
                                matched_from.setdefault(extra, keyword)
            if targets:
                q = Q()
                for target in targets:
                    q |= Q(untappd_style__icontains=target)
                candidates = priced.filter(q)[:300]
                pool = self._score_pool(candidates, 60)
                for rec in pool:
                    candidate_fine = rec.beer.untappd_style.lower()
                    if candidate_fine and candidate_fine in fine_styles:
                        continue
                    rec._adjacent_from = next(
                        (matched_from[tgt] for tgt in targets
                         if tgt in candidate_fine), None,
                    )
                    adjacent.append(rec)
                adjacent = adjacent[:30]
        if not adjacent:
            # Fallback: unseen fine styles inside familiar categories.
            pool = self._score_pool(
                priced.filter(style_category__in=top_styles)[:300], 60
            )
            adjacent = [
                rec for rec in pool
                if rec.beer.untappd_style.lower() not in fine_styles
            ][:30]
            for rec in adjacent:
                rec._adjacent_from = None

        # WILDCARD: categories the user has never had, high floor.
        known_cats = [c for c in self.style_counts.keys() if c]
        wildcard = self._score_pool(
            priced.exclude(style_category__in=known_cats)
            .filter(untappd_rating__gte=4.0)[:300],
            30,
        )
        if not wildcard:
            wildcard = self._score_pool(
                priced.filter(untappd_rating__gte=4.2)
                .exclude(style_category__in=top_styles)[:300],
                30,
            )
        if adventurous:
            random.shuffle(wildcard)

        # Last-resort pool shared by all roles when their own pool runs dry.
        general = self._score_pool(priced[:400], 60)

        return {
            ROLE_SAFE: safe,
            ROLE_ADJACENT: adjacent,
            ROLE_WILDCARD: wildcard,
            "general": general,
        }

    # ------------------------------------------------------------------
    # Selection

    def _select(self, locked_slots, roles_to_fill, pools, vendor_counts):
        picked = list(locked_slots)
        picked_ids = {s.beer.shopify_id for s in picked}

        for role in roles_to_fill:
            rec = self._pick_from_pool(
                pools, role, picked_ids, vendor_counts, VENDOR_CAP
            )
            if rec is None:
                rec = self._pick_from_pool(
                    pools, role, picked_ids, vendor_counts, VENDOR_CAP_RELAXED
                )
            if rec is None:
                continue
            slot = SixpackSlot(position=0, role=role, locked=False, beer=rec.beer)
            slot._rec = rec
            picked.append(slot)
            picked_ids.add(rec.beer.shopify_id)
            brand = _brand_key(rec.beer)
            if brand:
                vendor_counts[brand] = vendor_counts.get(brand, 0) + 1

        return picked

    def _pick_from_pool(self, pools, role, picked_ids, vendor_counts, cap):
        def allowed(rec):
            if rec.beer.shopify_id in picked_ids:
                return False
            brand = _brand_key(rec.beer)
            return brand is None or vendor_counts.get(brand, 0) < cap

        for pool in (pools.get(role, []), pools.get("general", [])):
            eligible = [rec for rec in pool[:12] if allowed(rec)]
            if not eligible:
                eligible = [rec for rec in pool if allowed(rec)]
            if eligible:
                weights = [max(rec.score, 1.0) for rec in eligible]
                return random.choices(eligible, weights=weights, k=1)[0]
        return None

    # ------------------------------------------------------------------
    # Budget fitting

    def _fit_budget(self, picked, pools, budget, total):
        low = budget * (1 - BUDGET_TOLERANCE)
        high = budget * (1 + BUDGET_TOLERANCE)

        for _ in range(MAX_SWAP_ITERATIONS):
            if low <= total <= high:
                break
            picked_ids = {s.beer.shopify_id for s in picked}
            best = None  # (new_total, slot, candidate_rec)
            for slot in picked:
                if slot.locked:
                    continue
                vendor_counts = {}
                for other in picked:
                    if other is slot:
                        continue
                    brand = _brand_key(other.beer)
                    if brand:
                        vendor_counts[brand] = vendor_counts.get(brand, 0) + 1
                for rec in pools.get(slot.role, []):
                    if rec.beer.shopify_id in picked_ids:
                        continue
                    cand_brand = _brand_key(rec.beer)
                    if cand_brand and vendor_counts.get(cand_brand, 0) >= VENDOR_CAP:
                        continue
                    new_total = total - float(slot.beer.price) + float(rec.beer.price)
                    if best is None or abs(new_total - budget) < abs(best[0] - budget):
                        best = (new_total, slot, rec)
            if best is None or abs(best[0] - budget) >= abs(total - budget):
                break
            new_total, slot, rec = best
            slot.beer = rec.beer
            slot._rec = rec
            total = new_total

        return round(total, 2)

    # ------------------------------------------------------------------
    # Reasons

    def _build_reasons(self, slot, adventurous) -> list:
        beer = slot.beer
        reasons = []

        if slot.role == ROLE_SAFE:
            pref = self.preferred_styles.get(beer.style_category)
            reasons.append({
                "code": "preferred_style",
                "params": {
                    "style": beer.style_category,
                    "avg_rating": pref["avg_rating"] if pref else None,
                },
            })
        elif slot.role == ROLE_ADJACENT:
            rec = getattr(slot, "_rec", None)
            from_style = getattr(rec, "_adjacent_from", None) if rec else None
            reasons.append({
                "code": "adjacent_style",
                "params": {
                    "from_style": from_style or beer.style_category,
                    "to_style": beer.untappd_style or beer.style_category,
                },
            })
        else:
            reasons.append({
                "code": "new_style",
                "params": {"style": beer.style_category or beer.style},
            })

        if self.liked_style_counts.get(beer.style_category):
            reasons.append({
                "code": "matches_your_likes",
                "params": {"style": beer.style_category},
            })
        if beer.rijpingsmethode:
            reasons.append({
                "code": "barrel_aged",
                "params": {"method": beer.rijpingsmethode},
            })
        if beer.untappd_rating and beer.untappd_rating >= 4.2:
            reasons.append({
                "code": "highly_rated",
                "params": {"rating": beer.untappd_rating},
            })
        brand = (getattr(beer, "merk", "") or "").strip() or (beer.vendor or "").strip()
        if (
            brand
            and brand.lower() not in SHOP_BRAND_NAMES
            and brand in self.brewery_counts
        ):
            reasons.append({
                "code": "known_brewery",
                "params": {"brewery": brand},
            })
        if adventurous and beer.year and beer.year <= date.today().year - 2:
            reasons.append({
                "code": "vintage",
                "params": {"year": beer.year},
            })
        volume = _volume_cl(beer.inhoud)
        if volume and volume >= 50:
            reasons.append({
                "code": "big_bottle",
                "params": {"inhoud": beer.inhoud},
            })

        return reasons


def _build_params(params: dict) -> dict:
    """
    build_pack() kwargs. Note `feedback` is deliberately absent: it configures
    the engine (constructor), not a single pack build.
    """
    return {
        "budget": float(params["budget"]),
        "count": int(params.get("count", DEFAULT_PACK_SIZE) or DEFAULT_PACK_SIZE),
        "adventurousness": params.get("adventurousness", "balanced"),
        "exclude_style_categories": params.get("exclude_style_categories", []),
        "include_alcohol_free": params.get("include_alcohol_free", False),
        "max_abv": params.get("max_abv"),
        "locked": params.get("locked", []),
        "exclude_ids": params.get("exclude", []),
    }


def get_sixpack_for_user(username: str, params: dict,
                         force_refresh: bool = False) -> Optional[dict]:
    """Build a sixpack for an Untappd user."""
    from recommendations.services.untappd_scraper import get_or_create_profile

    profile_data = get_or_create_profile(username, force_refresh=force_refresh)
    if not profile_data:
        logger.warning(f"Could not get profile for {username}")
        return None

    profile_data = dict(profile_data)
    profile_data.setdefault("profile_type", "untappd")
    engine = SixpackEngine(profile_data, feedback=params.get("feedback"))
    return engine.build_pack(**_build_params(params))


def get_sixpack_for_guest(params: dict) -> dict:
    """
    Build a sixpack synchronously for an anonymous guest — no Untappd/
    Shopify profile, no cache lookup. Swipe feedback (`params["feedback"]`,
    required by the serializer for guest requests) is the only signal.
    """
    profile_data = {"profile_type": "guest"}
    engine = SixpackEngine(profile_data, feedback=params.get("feedback"))
    return engine.build_pack(**_build_params(params))


def get_sixpack_for_email(email: str, params: dict,
                          force_refresh: bool = False) -> Optional[dict]:
    """Build a sixpack for a Shopify customer by order history."""
    from recommendations.services.shopify_customer import get_or_create_profile_from_email

    profile_data = get_or_create_profile_from_email(email, force_refresh=force_refresh)
    if not profile_data:
        logger.warning(f"Could not get profile for email {email}")
        return None

    profile_data = dict(profile_data)
    profile_data["profile_type"] = "shopify"
    engine = SixpackEngine(profile_data, feedback=params.get("feedback"))
    return engine.build_pack(**_build_params(params))
