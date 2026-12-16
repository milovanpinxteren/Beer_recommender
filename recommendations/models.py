from django.db import models


class Beer(models.Model):
    """
    Local cache of beer products from Shopify.
    Synced daily to enable fast recommendation queries.
    """
    # Shopify identifiers
    shopify_id = models.CharField(max_length=100, unique=True, db_index=True)
    variant_id = models.CharField(max_length=100, blank=True, db_index=True)  # For Add to Cart
    handle = models.CharField(max_length=255)
    
    # Basic product info
    title = models.CharField(max_length=500)
    vendor = models.CharField(max_length=255, blank=True)  # Shopify vendor (usually the shop itself)
    merk = models.CharField(max_length=255, blank=True)  # actual brewery, from custom.merk
    product_type = models.CharField(max_length=100, blank=True)  # Shopify productType (Beer/Auction/Fee/...)
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    product_url = models.CharField(max_length=500, blank=True)
    image_url = models.URLField(max_length=1000, blank=True)
    
    # Beer attributes (from Shopify metafields)
    abv = models.FloatField(null=True, blank=True, db_index=True)  # alcoholpercentage
    ibu = models.IntegerField(null=True, blank=True)  # untappd_ibu
    style = models.CharField(max_length=100, blank=True, db_index=True)  # soort_bier
    untappd_style = models.CharField(max_length=200, blank=True)  # untappd_style (detailed)
    country = models.CharField(max_length=100, blank=True, db_index=True)  # land_van_herkomst
    year = models.IntegerField(null=True, blank=True)  # brouwjaar
    rijpingsmethode = models.CharField(max_length=255, blank=True)  # barrel aging method
    inhoud = models.CharField(max_length=50, blank=True)  # volume, e.g. "33cl"
    
    # Untappd data
    untappd_url = models.URLField(max_length=500, blank=True)
    untappd_rating = models.FloatField(null=True, blank=True, db_index=True)
    untappd_rating_count = models.IntegerField(null=True, blank=True)
    
    # Inventory and status
    in_stock = models.BooleanField(default=True, db_index=True)
    inventory_quantity = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True, db_index=True)  # Product is active in Shopify (not draft/archived)

    # Derived/computed fields for recommendations
    style_category = models.CharField(max_length=50, blank=True, db_index=True)
    country_region = models.CharField(max_length=50, blank=True, db_index=True)
    price_bucket = models.CharField(max_length=20, blank=True, db_index=True)

    # Crowd-popularity signal. Denormalized nightly from SwipeSignal by
    # refresh_crowd_stats() (see services/crowd.py) so scoring never has to
    # aggregate swipes per-request. Skips are excluded from both counts.
    crowd_likes = models.IntegerField(default=0)
    crowd_dislikes = models.IntegerField(default=0)
    
    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_synced = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        ordering = ['-untappd_rating', '-untappd_rating_count']
        indexes = [
            models.Index(fields=['style_category', 'in_stock']),
            models.Index(fields=['country', 'in_stock']),
            models.Index(fields=['abv', 'in_stock']),
        ]
    
    def __str__(self):
        return f"{self.title} ({self.vendor})"
    
    def save(self, *args, **kwargs):
        # Auto-compute derived fields before saving
        self.style_category = self.compute_style_category()
        self.country_region = self.compute_country_region()
        self.price_bucket = self.compute_price_bucket()
        # Since Django 5.0, update_or_create() passes update_fields to save();
        # widen it so the recomputed derived fields are actually persisted.
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            kwargs["update_fields"] = set(update_fields) | {
                "style_category", "country_region", "price_bucket",
            }
        super().save(*args, **kwargs)
    
    def compute_style_category(self) -> str:
        """Map detailed style to broad category."""
        from recommendations.services.style_mapper import get_style_category
        return get_style_category(self.style, self.untappd_style)
    
    def compute_country_region(self) -> str:
        """Map country to region for broader matching."""
        from recommendations.services.style_mapper import get_country_region
        return get_country_region(self.country)
    
    def compute_price_bucket(self) -> str:
        """Categorize price into buckets."""
        if not self.price:
            return 'unknown'
        price = float(self.price)
        if price < 5:
            return 'budget'
        elif price < 10:
            return 'standard'
        elif price < 20:
            return 'premium'
        elif price < 40:
            return 'high-end'
        else:
            return 'luxury'


class CachedUserProfile(models.Model):
    """
    Cached user profiles to avoid repeated scraping/fetching.
    Supports both Untappd profiles and Shopify customer order history.
    Expires after 24 hours.
    """
    PROFILE_TYPE_CHOICES = [
        ('untappd', 'Untappd'),
        ('shopify', 'Shopify Email'),
    ]

    untappd_username = models.CharField(max_length=100, db_index=True)
    email = models.EmailField(blank=True, null=True, db_index=True)
    profile_type = models.CharField(
        max_length=20,
        choices=PROFILE_TYPE_CHOICES,
        default='untappd',
        db_index=True
    )

    # Cached profile data (JSON)
    profile_data = models.JSONField(null=True, blank=True)

    # Status
    is_valid = models.BooleanField(default=True)  # False if profile is private/not found
    error_message = models.CharField(max_length=500, blank=True)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        # Unique constraint: either untappd_username for untappd type, or email for shopify type
        constraints = [
            models.UniqueConstraint(
                fields=['untappd_username'],
                condition=models.Q(profile_type='untappd'),
                name='unique_untappd_username'
            ),
            models.UniqueConstraint(
                fields=['email'],
                condition=models.Q(profile_type='shopify'),
                name='unique_shopify_email'
            ),
        ]

    def __str__(self):
        identifier = self.email if self.profile_type == 'shopify' else self.untappd_username
        return f"{identifier} ({self.profile_type}, {'valid' if self.is_valid else 'invalid'})"

    def is_expired(self, hours: int = None) -> bool:
        """
        Check if cached profile is older than given hours.

        Defaults to UNTAPPD_PROFILE_CACHE_HOURS. This matters operationally:
        the Untappd API allows only 100 calls/hour and a profile costs several
        calls, so a short TTL across many linked users exhausts the budget.
        Taste profiles change slowly, so a long TTL is appropriate.
        """
        from django.conf import settings
        from django.utils import timezone
        from datetime import timedelta

        if hours is None:
            hours = getattr(settings, 'UNTAPPD_PROFILE_CACHE_HOURS', 168)
        return self.updated_at < timezone.now() - timedelta(hours=hours)

    @property
    def display_name(self) -> str:
        """Get a display name for this profile."""
        if self.profile_type == 'shopify':
            if self.profile_data and self.profile_data.get('display_name'):
                return self.profile_data['display_name']
            return self.email or self.untappd_username
        return self.untappd_username


class SyncLog(models.Model):
    """Track Shopify sync runs for monitoring."""
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    
    products_processed = models.IntegerField(default=0)
    products_created = models.IntegerField(default=0)
    products_updated = models.IntegerField(default=0)
    errors = models.TextField(blank=True)
    
    status = models.CharField(
        max_length=20,
        choices=[
            ('running', 'Running'),
            ('completed', 'Completed'),
            ('failed', 'Failed'),
        ],
        default='running'
    )
    
    class Meta:
        ordering = ['-started_at']
    
    def __str__(self):
        return f"Sync {self.started_at.strftime('%Y-%m-%d %H:%M')} - {self.status}"


class SwipeSignal(models.Model):
    """
    One user's latest verdict on one beer, ingested from the sibling loyalty
    app's "Bierhoppen" swipe feature (stage 1 of the learning pipeline).

    Unlike FeedbackSerializer's inline per-request feedback (stateless, never
    persisted), these rows ARE persisted so they can be aggregated into
    crowd-popularity stats (see services/crowd.py) across all users.

    Pseudonymous by design: `user_key` is an opaque id ('u:<loyalty user id>'
    for members, 'g:<session>' for guests) and is NEVER an email or other
    directly-identifying value. `customer_key` is the dual-signal join key
    (sha256 hexdigest of the Shopify customer id) used to later correlate
    swipe behavior with purchase history; it stays blank for guests/unlinked
    members.
    """
    VERDICT_CHOICES = [
        ('like', 'Like'),
        ('dislike', 'Dislike'),
        ('skip', 'Skip'),
    ]
    SOURCE_CHOICES = [
        ('member', 'Member'),
        ('guest', 'Guest'),
    ]

    user_key = models.CharField(max_length=64, db_index=True)
    shopify_id = models.CharField(max_length=50, db_index=True)
    customer_key = models.CharField(max_length=64, blank=True, default='', db_index=True)
    verdict = models.CharField(max_length=10, choices=VERDICT_CHOICES)
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    source = models.CharField(max_length=16, choices=SOURCE_CHOICES)
    swiped_at = models.DateTimeField()
    boosted = models.BooleanField(
        default=False,
        help_text=(
            "True when this serving was a merchant-pushed DeckBoost card "
            "(loyalty app feature). Boosted servings bias exposure, so this "
            "is stored for future training-time correction; not yet used "
            "anywhere (see services/like_model.py)."
        ),
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('user_key', 'shopify_id')]
        ordering = ['-swiped_at']

    def __str__(self):
        return f"{self.user_key} -> {self.shopify_id}: {self.verdict}"


class OrderLine(models.Model):
    """
    One product line from a paid Shopify order (stage 2 of the learning
    pipeline: order-line corpus + item-item similarity, see
    services/order_sync.py and services/similarity.py).

    Synced incrementally by services/order_sync.py (management command
    `sync_order_lines`, NEVER run inside a web request). Feeds the
    co-purchase similarity table built by services/similarity.py.

    `customer_key` uses the SAME hashing as SwipeSignal.customer_key (sha256
    hexdigest of str(shopify customer id)) so purchase and swipe behavior can
    later be correlated without storing a raw customer id; blank for orders
    with no customer attached.
    """
    shopify_order_id = models.CharField(max_length=64, db_index=True)
    customer_key = models.CharField(max_length=64, blank=True, default='', db_index=True)
    shopify_product_id = models.CharField(max_length=50, db_index=True)
    quantity = models.PositiveIntegerField(default=1)
    ordered_at = models.DateTimeField(db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('shopify_order_id', 'shopify_product_id')]

    def __str__(self):
        return f"order {self.shopify_order_id}: product {self.shopify_product_id} x{self.quantity}"


class OrderSyncState(models.Model):
    """
    Singleton incremental-sync cursor for services/order_sync.py (stage 2 of
    the learning pipeline). Mirrors the SyncLog/`load()` singleton idiom used
    elsewhere in this app: always fetched via `OrderSyncState.load()`.
    """
    last_synced_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"OrderSyncState(last_synced_at={self.last_synced_at})"

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class BeerSimilarity(models.Model):
    """
    Item-item co-purchase/co-like similarity table (stage 2 of the learning
    pipeline). Rebuilt wholesale (delete-all + bulk_create, see
    services/similarity.py:refresh_similarity) from OrderLine purchase
    baskets and SwipeSignal likes — never hand-edited. Read by
    RecommendationEngine._score_similar_to_likes.
    """
    shopify_product_id = models.CharField(max_length=50, db_index=True)
    similar_product_id = models.CharField(max_length=50)
    score = models.FloatField()
    rank = models.PositiveSmallIntegerField()

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('shopify_product_id', 'similar_product_id')]
        ordering = ['shopify_product_id', 'rank']
        verbose_name_plural = "Beer similarities"

    def __str__(self):
        return f"{self.shopify_product_id} ~ {self.similar_product_id} ({self.score:.3f})"


class StyleSimilarity(models.Model):
    """
    Style-level similarity matrix (stage 2.5 of the learning pipeline).
    Rebuilt wholesale (delete-all + bulk_create, see
    services/style_similarity.py:refresh_style_similarity) from two
    automatic sources: Untappd family taxonomy + catalog content-feature
    distance (ABV, price, barrel-aging share) — never hand-edited.

    `style`/`similar_style` are effective_style() values (see
    services/taxonomy.py): the beer's shop `style` field, or — when that's
    a placeholder ('', 'Overig', 'Onbekend') — the parsed Untappd family.
    A placeholder style itself never appears as a row or column: nothing
    smooths into or out of a style we don't actually know.

    Read by RecommendationEngine._score_style_smoothing (affinity
    smoothing / partial-credit style scoring) and, as a secondary
    preference over the hand-made ADJACENT_STYLES map, by
    SixpackEngine's ADJACENT pool builder.
    """
    style = models.CharField(max_length=100, db_index=True)
    similar_style = models.CharField(max_length=100)
    score = models.FloatField()

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('style', 'similar_style')]
        ordering = ['style', '-score']
        verbose_name_plural = "Style similarities"

    def __str__(self):
        return f"{self.style} ~ {self.similar_style} ({self.score:.3f})"


class ModelSnapshot(models.Model):
    """
    One nightly-trained global like-model (stage 3 of the learning
    pipeline, see services/like_model.py:train_like_model). Coefficients
    live in the DATABASE, not a pickled file on disk, so a fresh deploy
    (new dyno/worker, empty filesystem) can never lose a trained model —
    that durability is the whole point of this table.

    Written ONLY by train_like_model(); never hand-edited (admin is
    read-only, same idiom as BeerSimilarity/StyleSimilarity).

    `active` marks the ONE snapshot RecommendationEngine._score_model
    reads (via services/like_model.py:get_active_snapshot_cached).
    train_like_model flips the previously active snapshot off in the SAME
    transaction it activates a new one, so there is always at most one
    active row. A new snapshot that fails the quality gates (n_train/AUC,
    see train_like_model) is still saved, with active=False, so its
    metrics stay visible here for monitoring — the previously active
    snapshot (if any) just keeps serving untouched.
    """
    version = models.PositiveIntegerField(unique=True, db_index=True)
    trained_at = models.DateTimeField(auto_now_add=True)
    n_train = models.PositiveIntegerField()

    # {auc, accuracy, like_rate, purchase_hit_rate, n_eval_users}. auc/
    # accuracy/like_rate are null when the eval split ended up empty;
    # purchase_hit_rate/n_eval_users are null when no eval-split user
    # qualified for the dual-signal purchase check (see train_like_model).
    metrics = models.JSONField(default=dict)

    # {feature_name: weight, ..., "intercept": float} — plain Python
    # floats (never numpy scalars), so inference never needs numpy, only
    # dict lookups + a dot product (see services/like_model.py:score_vector).
    coefficients = models.JSONField(default=dict)

    # Vocab (style/country top-N buckets) + normalization params (z-score
    # means/stds) computed once at training time — inference reads this
    # straight from the snapshot so its feature vector can never drift
    # from the one the coefficients were actually fit on.
    feature_spec = models.JSONField(default=dict)

    active = models.BooleanField(default=False, db_index=True)

    class Meta:
        ordering = ['-version']

    def __str__(self):
        state = 'active' if self.active else 'inactive'
        return f"ModelSnapshot v{self.version} ({state}, n_train={self.n_train})"


class NightlyRun(models.Model):
    """
    One execution of `manage.py run_nightly` — the command that replaced the
    old `&&`-chained dokku cron line (sync_shopify && refresh_crowd_stats &&
    ... && train_like_model). That chain died nightly on Shopify THROTTLED
    errors in sync_shopify, which meant `&&` stopped it there and the five
    downstream steps silently never ran. run_nightly instead runs every step
    unconditionally and records what happened here, so a partial night is
    visible in the admin instead of invisible in a cron log nobody reads.

    `steps` is a JSON list of `{"step", "ok", "seconds", "detail"}`, one
    entry per management command, appended (and saved) as each step
    finishes — so a hard crash mid-run still leaves a usable partial
    record instead of nothing. `success` is True only when every step's
    `ok` was True.

    Written ONLY by run_nightly(); never hand-edited (admin is read-only,
    same idiom as BeerSimilarity/StyleSimilarity/ModelSnapshot).
    """
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    success = models.BooleanField(default=False)

    # [{"step": "sync_shopify", "ok": true, "seconds": 12.3, "detail": "..."}, ...]
    steps = models.JSONField(default=list)

    class Meta:
        ordering = ['-started_at']

    def __str__(self):
        state = 'success' if self.success else 'failed/incomplete'
        return f"NightlyRun {self.started_at.strftime('%Y-%m-%d %H:%M')} ({state})"
