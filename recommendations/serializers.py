"""
DRF Serializers for the recommendations API.
"""

from rest_framework import serializers
from recommendations.models import Beer, SwipeSignal


class BeerSerializer(serializers.ModelSerializer):
    """Serializer for Beer model."""

    class Meta:
        model = Beer
        fields = [
            "id",
            "shopify_id",
            "variant_id",
            "handle",
            "title",
            "vendor",
            "merk",
            "price",
            "product_url",
            "image_url",
            "abv",
            "ibu",
            "style",
            "untappd_style",
            "country",
            "year",
            "rijpingsmethode",
            "inhoud",
            "untappd_url",
            "untappd_rating",
            "untappd_rating_count",
            "in_stock",
            "style_category",
            "country_region",
            "price_bucket",
        ]


class BeerMinimalSerializer(serializers.ModelSerializer):
    """Minimal serializer for beer lists."""

    class Meta:
        model = Beer
        fields = [
            "shopify_id",
            "handle",
            "title",
            "vendor",
            "price",
            "image_url",
            "abv",
            "untappd_rating",
            "style_category",
            "in_stock",
        ]


class RecommendedBeerSerializer(serializers.Serializer):
    """Serializer for a recommended beer with scoring."""
    beer = BeerSerializer()
    score = serializers.FloatField()
    reasons = serializers.ListField(child=serializers.CharField())
    is_tried = serializers.BooleanField()
    confidence = serializers.CharField()


class ProfileSummarySerializer(serializers.Serializer):
    """Serializer for user profile summary."""
    total_checkins = serializers.IntegerField()
    unique_beers = serializers.IntegerField()
    top_styles = serializers.ListField(child=serializers.CharField())
    avg_rating = serializers.FloatField()
    abv_range = serializers.CharField()


class RecommendationResultSerializer(serializers.Serializer):
    """Serializer for complete recommendation response."""
    username = serializers.CharField()
    display_name = serializers.CharField(required=False, allow_blank=True)
    profile_type = serializers.CharField(required=False, default='untappd')
    recommendations = RecommendedBeerSerializer(many=True)
    tried_beers = RecommendedBeerSerializer(many=True)
    discovery_picks = RecommendedBeerSerializer(many=True)
    profile_summary = ProfileSummarySerializer()


class FeedbackSerializer(serializers.Serializer):
    """
    Explicit per-user swipe feedback ("Bierhoppen" in the loyalty app),
    passed INLINE with every request.

    The service stays stateless: nothing user-specific is stored, these ids
    only shape the scoring of this one response. Values are Shopify product
    ids as strings or integers (coerced to the string form of
    Beer.shopify_id); ids unknown to the local catalog are silently ignored.

    `skipped_ids` ("ken ik niet") is accepted and validated but is
    deliberately NOT used in scoring or candidate selection yet.
    """

    MAX_IDS = 1000

    liked_ids = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        max_length=MAX_IDS,
        help_text="Shopify product ids the user swiped as liked",
    )
    disliked_ids = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        max_length=MAX_IDS,
        help_text="Shopify product ids the user swiped away (hard-excluded)",
    )
    skipped_ids = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        max_length=MAX_IDS,
        help_text=(
            "Shopify product ids the user marked as 'ken ik niet'. "
            "Accepted and validated, but currently UNUSED in scoring."
        ),
    )


class RecommendationRequestSerializer(serializers.Serializer):
    """
    Serializer for recommendation request parameters.
    Accepts either 'username' (Untappd) or 'email' (Shopify customer).
    """
    username = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Untappd username"
    )
    email = serializers.EmailField(
        required=False,
        allow_blank=True,
        help_text="Customer email address (for Shopify order-based recommendations)"
    )
    limit = serializers.IntegerField(
        required=False,
        default=10,
        min_value=1,
        max_value=50,
        help_text="Number of recommendations to return"
    )
    force_refresh = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Force re-fetch of user profile"
    )
    style_filter = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Filter to specific style category"
    )
    country_filter = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Filter to specific country or region"
    )
    price_max = serializers.DecimalField(
        required=False,
        max_digits=10,
        decimal_places=2,
        help_text="Maximum price filter"
    )
    include_out_of_stock = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Include out of stock beers"
    )
    async_mode = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Return task ID immediately instead of waiting"
    )
    feedback = FeedbackSerializer(
        required=False,
        help_text="Inline swipe feedback; absent or empty = no effect"
    )

    def validate(self, attrs):
        """Ensure either username or email is provided, but not both."""
        username = attrs.get('username', '').strip()
        email = attrs.get('email', '').strip()

        if not username and not email:
            raise serializers.ValidationError(
                "Either 'username' (Untappd) or 'email' (for order history) must be provided."
            )

        if username and email:
            raise serializers.ValidationError(
                "Please provide either 'username' or 'email', not both."
            )

        # Clean up empty strings
        if not username:
            attrs.pop('username', None)
        if not email:
            attrs.pop('email', None)

        return attrs


class SixpackLockedSlotSerializer(serializers.Serializer):
    """A locked slot the client wants to keep during a re-spin."""
    shopify_id = serializers.CharField()
    role = serializers.ChoiceField(choices=["safe", "adjacent", "wildcard"])


class SixpackRequestSerializer(serializers.Serializer):
    """Request parameters for the sixpack generator."""
    username = serializers.CharField(required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)
    guest = serializers.BooleanField(
        required=False, default=False,
        help_text=(
            "Anonymous request: no username/email, answered synchronously "
            "from swipe feedback alone (requires `feedback` with at least "
            "one liked or disliked id)."
        ),
    )
    count = serializers.IntegerField(
        required=False, default=6, min_value=1, max_value=10,
        help_text="Number of beers in the pack (1-10, default 6).",
    )
    budget = serializers.DecimalField(
        max_digits=10, decimal_places=2, min_value=5, max_value=250
    )
    exclude_style_categories = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    include_alcohol_free = serializers.BooleanField(required=False, default=False)
    adventurousness = serializers.ChoiceField(
        choices=["safe", "balanced", "adventurous"], required=False, default="balanced"
    )
    max_abv = serializers.FloatField(required=False, allow_null=True)
    locked = SixpackLockedSlotSerializer(many=True, required=False, default=list)
    exclude = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    force_refresh = serializers.BooleanField(required=False, default=False)
    feedback = FeedbackSerializer(
        required=False,
        help_text="Inline swipe feedback; absent or empty = no effect"
    )

    def validate(self, attrs):
        username = attrs.get('username', '').strip()
        email = attrs.get('email', '').strip()
        guest = attrs.get('guest', False)
        count = attrs.get('count', 6)

        if guest:
            if username or email:
                raise serializers.ValidationError(
                    "Guest requests must not include 'username' or 'email'."
                )
            feedback = attrs.get('feedback') or {}
            liked = feedback.get('liked_ids') or []
            disliked = feedback.get('disliked_ids') or []
            if not liked and not disliked:
                raise serializers.ValidationError(
                    "Guest requests require 'feedback' with at least one "
                    "liked or disliked id."
                )
        else:
            if not username and not email:
                raise serializers.ValidationError(
                    "Either 'username' (Untappd) or 'email' (for order history) must be provided."
                )
            if username and email:
                raise serializers.ValidationError(
                    "Please provide either 'username' or 'email', not both."
                )

        if not username:
            attrs.pop('username', None)
        if not email:
            attrs.pop('email', None)

        locked = attrs.get('locked') or []
        if len(locked) > count:
            raise serializers.ValidationError(
                f"At most {count} slot(s) can be locked."
            )
        locked_ids = {item['shopify_id'] for item in locked}
        if locked_ids & set(attrs.get('exclude') or []):
            raise serializers.ValidationError(
                "Locked beers cannot also be in the exclude list."
            )

        return attrs


class SixpackSlotSerializer(serializers.Serializer):
    """One slot in a generated sixpack."""
    position = serializers.IntegerField()
    role = serializers.CharField()
    locked = serializers.BooleanField()
    beer = BeerSerializer()
    reasons = serializers.ListField(child=serializers.DictField())


class SixpackResultSerializer(serializers.Serializer):
    """Complete sixpack response."""
    profile_type = serializers.CharField()
    slots = SixpackSlotSerializer(many=True)
    pack_value = serializers.DecimalField(max_digits=10, decimal_places=2)
    budget = serializers.DecimalField(max_digits=10, decimal_places=2)
    within_budget = serializers.BooleanField()


class SyncStatusSerializer(serializers.Serializer):
    """Serializer for sync status response."""
    status = serializers.CharField()
    last_sync = serializers.DateTimeField(allow_null=True)
    total_beers = serializers.IntegerField()
    in_stock_beers = serializers.IntegerField()


class StyleCategorySerializer(serializers.Serializer):
    """Serializer for style category list."""
    category = serializers.CharField()
    count = serializers.IntegerField()


class ErrorSerializer(serializers.Serializer):
    """Serializer for error responses."""
    error = serializers.CharField()
    detail = serializers.CharField(required=False)


class SwipeSignalItemSerializer(serializers.Serializer):
    """
    One swipe event from the loyalty app's "Bierhoppen" feature.

    `user_key`/`customer_key` are opaque pseudonymous ids (see SwipeSignal
    model docstring) — never emails. `shopify_id` is validated as non-blank
    only; unknown ids are accepted (the catalog may lag behind the swipe UI)
    and simply won't match a Beer row when refresh_crowd_stats() aggregates.

    `boosted` is OPTIONAL (merchant-pushed "DeckBoost" cards, a loyalty-app
    feature): absent or null both mean False, any JSON-truthy boolean means
    True. Unknown/extra keys in a signal dict are tolerated — this is a
    plain Serializer that only looks at the fields it declares, so the
    loyalty app can add fields independently of this service's deploys.
    """
    user_key = serializers.CharField(max_length=64)
    shopify_id = serializers.CharField(max_length=50)
    customer_key = serializers.CharField(
        max_length=64, required=False, allow_blank=True, default=''
    )
    verdict = serializers.ChoiceField(choices=SwipeSignal.VERDICT_CHOICES)
    price = serializers.DecimalField(
        max_digits=10, decimal_places=2, required=False, allow_null=True, default=None
    )
    source = serializers.ChoiceField(choices=SwipeSignal.SOURCE_CHOICES)
    swiped_at = serializers.DateTimeField()
    boosted = serializers.BooleanField(required=False, allow_null=True, default=False)


class SwipeSignalBatchSerializer(serializers.Serializer):
    """
    Request body for POST /api/signals/swipes/.

    Capped at 1000 items per batch (the loyalty app batches/flushes swipe
    events; a single oversized batch is rejected outright rather than
    partially processed).
    """
    MAX_SIGNALS = 1000

    signals = SwipeSignalItemSerializer(many=True, max_length=MAX_SIGNALS)
