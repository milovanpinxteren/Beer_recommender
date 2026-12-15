"""
URL configuration for recommendations API.
"""

from django.urls import path
from recommendations.views import (
    RecommendationsView,
    SixpackView,
    TaskStatusView,
    BeerListView,
    BeerDetailView,
    BeerSimilarView,
    StylesView,
    CountriesView,
    SyncStatusView,
    TriggerSyncView,
    TasteProfileView,
    SwipeSignalIngestView,
    health_check,
)

urlpatterns = [
    # Health check
    path("health/", health_check, name="health_check"),

    # Recommendations
    path("recommendations/", RecommendationsView.as_view(), name="recommendations"),

    # Personalized sixpack generator
    path("sixpack/", SixpackView.as_view(), name="sixpack"),

    # Task status (for async recommendations)
    path("tasks/<str:task_id>/", TaskStatusView.as_view(), name="task_status"),

    # Taste profile (for visualizations)
    path("profile/<str:username>/", TasteProfileView.as_view(), name="taste_profile"),

    # Beer catalog
    path("beers/", BeerListView.as_view(), name="beer_list"),
    path("beers/<str:shopify_id>/", BeerDetailView.as_view(), name="beer_detail"),
    path("beers/<str:shopify_id>/similar/", BeerSimilarView.as_view(), name="beer_similar"),

    # Filters
    path("styles/", StylesView.as_view(), name="styles"),
    path("countries/", CountriesView.as_view(), name="countries"),

    # Sync management
    path("sync/status/", SyncStatusView.as_view(), name="sync_status"),
    path("sync/trigger/", TriggerSyncView.as_view(), name="sync_trigger"),

    # Swipe-signal ingestion (from the sibling loyalty app's "Bierhoppen")
    path("signals/swipes/", SwipeSignalIngestView.as_view(), name="swipe_signal_ingest"),
]
