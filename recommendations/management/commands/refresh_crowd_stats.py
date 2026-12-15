"""
Management command to recompute Beer.crowd_likes / Beer.crowd_dislikes from
SwipeSignal rows (stage 1 of the learning pipeline).

Usage:
    python manage.py refresh_crowd_stats

Chained after the nightly Shopify catalog sync via dokku cron — see the
"sync_shopify && refresh_crowd_stats" entry in app.json.
"""

from django.core.management.base import BaseCommand
from recommendations.services.crowd import refresh_crowd_stats


class Command(BaseCommand):
    help = 'Recompute Beer.crowd_likes / Beer.crowd_dislikes from SwipeSignal'

    def handle(self, *args, **options):
        self.stdout.write('Refreshing crowd stats...')

        try:
            stats = refresh_crowd_stats()

            self.stdout.write(self.style.SUCCESS(
                f"Crowd stats refreshed!\n"
                f"  Beers considered: {stats['beers_considered']}\n"
                f"  Beers updated: {stats['beers_updated']}\n"
                f"  Shopify ids with signals: {stats['shopify_ids_with_signals']}"
            ))
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Crowd stats refresh failed: {str(e)}"))
            raise
