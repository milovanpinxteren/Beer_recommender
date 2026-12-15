"""
Management command to rebuild BeerSimilarity (stage 2 of the learning
pipeline) from OrderLine purchase baskets + SwipeSignal likes.

Usage:
    python manage.py refresh_similarity

Chained nightly via dokku cron AFTER sync_order_lines — see app.json.
"""

from django.core.management.base import BaseCommand
from recommendations.services.similarity import refresh_similarity


class Command(BaseCommand):
    help = "Rebuild BeerSimilarity from OrderLine purchases + SwipeSignal likes"

    def handle(self, *args, **options):
        self.stdout.write("Refreshing item-item similarity...")

        try:
            stats = refresh_similarity()

            self.stdout.write(self.style.SUCCESS(
                f"Similarity refreshed!\n"
                f"  Products with neighbors: {stats['products_with_neighbors']}\n"
                f"  Rows created: {stats['rows_created']}"
            ))
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Similarity refresh failed: {str(e)}"))
            raise
