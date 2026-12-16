from django.contrib import admin, messages
from django.shortcuts import redirect
from django.urls import path
from recommendations.models import (
    Beer, CachedUserProfile, SyncLog, SwipeSignal, OrderLine, BeerSimilarity,
    StyleSimilarity, ModelSnapshot, NightlyRun,
)


@admin.register(Beer)
class BeerAdmin(admin.ModelAdmin):
    list_display = ["title", "vendor", "style_category", "country", "untappd_rating", "price", "in_stock"]
    list_filter = ["style_category", "country_region", "in_stock", "price_bucket"]
    search_fields = ["title", "vendor", "handle"]
    readonly_fields = ["shopify_id", "created_at", "updated_at", "last_synced"]
    ordering = ["-untappd_rating"]
    change_list_template = "admin/beer_changelist.html"

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path('sync-shopify/', self.admin_site.admin_view(self.sync_shopify), name='sync-shopify'),
        ]
        return custom_urls + urls

    def sync_shopify(self, request):
        from recommendations.tasks import sync_shopify_catalog
        try:
            task = sync_shopify_catalog.delay()
            messages.success(
                request,
                f"Sync started in background! Task ID: {task.id}. "
                f"Check the Sync Log for results."
            )
        except Exception as e:
            messages.error(request, f"Failed to start sync: {str(e)}")
        return redirect("..")


@admin.register(CachedUserProfile)
class CachedUserProfileAdmin(admin.ModelAdmin):
    list_display = ["untappd_username", "is_valid", "updated_at"]
    list_filter = ["is_valid"]
    search_fields = ["untappd_username", "email"]
    readonly_fields = ["created_at", "updated_at"]


@admin.register(SyncLog)
class SyncLogAdmin(admin.ModelAdmin):
    list_display = ["started_at", "status", "products_processed", "products_created", "products_updated"]
    list_filter = ["status"]
    readonly_fields = ["started_at", "completed_at"]


@admin.register(SwipeSignal)
class SwipeSignalAdmin(admin.ModelAdmin):
    """Read-only: rows arrive via the ingestion API, never hand-edited."""
    list_display = ["user_key", "shopify_id", "verdict", "source", "boosted", "swiped_at"]
    list_filter = ["verdict", "source", "boosted"]
    search_fields = ["user_key", "shopify_id", "customer_key"]
    readonly_fields = [f.name for f in SwipeSignal._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(OrderLine)
class OrderLineAdmin(admin.ModelAdmin):
    """Read-only: rows arrive via sync_order_lines, never hand-edited."""
    list_display = ["shopify_order_id", "shopify_product_id", "quantity", "ordered_at"]
    list_filter = ["ordered_at"]
    search_fields = ["shopify_order_id", "shopify_product_id", "customer_key"]
    readonly_fields = [f.name for f in OrderLine._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(BeerSimilarity)
class BeerSimilarityAdmin(admin.ModelAdmin):
    """Read-only: rows are rebuilt wholesale by refresh_similarity, never hand-edited."""
    list_display = ["shopify_product_id", "similar_product_id", "rank", "score"]
    list_filter = ["rank"]
    search_fields = ["shopify_product_id", "similar_product_id"]
    readonly_fields = [f.name for f in BeerSimilarity._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(StyleSimilarity)
class StyleSimilarityAdmin(admin.ModelAdmin):
    """Read-only: rows are rebuilt wholesale by refresh_style_similarity, never hand-edited."""
    list_display = ["style", "similar_style", "score"]
    search_fields = ["style", "similar_style"]
    readonly_fields = [f.name for f in StyleSimilarity._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(ModelSnapshot)
class ModelSnapshotAdmin(admin.ModelAdmin):
    """Read-only: rows are written only by train_like_model(), never hand-edited."""
    list_display = ["version", "trained_at", "active", "n_train", "auc", "purchase_hit_rate"]
    list_filter = ["active"]
    readonly_fields = [f.name for f in ModelSnapshot._meta.fields]
    ordering = ["-version"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(description="AUC")
    def auc(self, obj):
        return (obj.metrics or {}).get("auc")

    @admin.display(description="Purchase hit rate")
    def purchase_hit_rate(self, obj):
        return (obj.metrics or {}).get("purchase_hit_rate")


@admin.register(NightlyRun)
class NightlyRunAdmin(admin.ModelAdmin):
    """Read-only: rows are written only by run_nightly(), never hand-edited."""
    list_display = ["started_at", "finished_at", "success", "steps_summary"]
    list_filter = ["success"]
    readonly_fields = [f.name for f in NightlyRun._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(description="Steps")
    def steps_summary(self, obj):
        if not obj.steps:
            return "-"
        return ", ".join(
            f"{step.get('step')}:{'ok' if step.get('ok') else 'FAIL'}"
            for step in obj.steps
        )
