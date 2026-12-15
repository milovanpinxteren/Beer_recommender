"""
Management command to sync Shopify order lines into OrderLine (stage 2 of
the learning pipeline: order-line corpus + item-item similarity).

Usage:
    python manage.py sync_order_lines                # cursor-driven (nightly default)
    python manage.py sync_order_lines --days 3        # safety bound, see run_sync() docstring
    python manage.py sync_order_lines --days 365      # first-run manual backfill at deploy

Must never be dispatched from a web request or Celery task — this is a
plain management command, run via dokku cron (see app.json) or by hand.
Chained nightly after refresh_crowd_stats; see that app.json cron entry.
"""

from django.core.management.base import BaseCommand
from recommendations.services.order_sync import run_sync


class Command(BaseCommand):
    help = "Sync Shopify order lines into OrderLine (stage 2 learning pipeline)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--days", type=int, default=None,
            help=(
                "Safety-bound lookback in days: always scan at least this "
                "far back regardless of the stored cursor. Omit to rely "
                "purely on the cursor (or the 365-day default on a "
                "brand-new install)."
            ),
        )

    def handle(self, *args, **options):
        self.stdout.write("Starting Shopify order-line sync...")

        try:
            stats = run_sync(days=options.get("days"))

            self.stdout.write(self.style.SUCCESS(
                f"Order-line sync completed!\n"
                f"  Since: {stats['since']}\n"
                f"  Orders seen: {stats['orders_seen']}\n"
                f"  Lines upserted: {stats['lines_upserted']}\n"
                f"  Lines skipped (no product id): {stats['lines_skipped_no_product']}\n"
                f"  Errors: {len(stats['errors'])}"
            ))

            if stats["errors"]:
                self.stdout.write(self.style.WARNING("\nErrors encountered:"))
                for error in stats["errors"][:10]:
                    self.stdout.write(f"  - {error}")
                if len(stats["errors"]) > 10:
                    self.stdout.write(f"  ... and {len(stats['errors']) - 10} more")

        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Order-line sync failed: {str(e)}"))
            raise
