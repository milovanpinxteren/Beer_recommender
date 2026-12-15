"""
Management command to rebuild StyleSimilarity (stage 2.5 of the learning
pipeline) from the active beer catalog.

Usage:
    python manage.py refresh_style_similarity

Chained nightly via dokku cron AFTER refresh_similarity — see app.json.
"""

from django.core.management.base import BaseCommand
from recommendations.services.style_similarity import refresh_style_similarity


class Command(BaseCommand):
    help = "Rebuild StyleSimilarity from the active beer catalog (Untappd family taxonomy + content features)"

    def handle(self, *args, **options):
        self.stdout.write("Refreshing style-level similarity...")

        try:
            stats = refresh_style_similarity()

            self.stdout.write(self.style.SUCCESS(
                f"Style similarity refreshed!\n"
                f"  Styles profiled: {stats['styles_profiled']}\n"
                f"  Rows created: {stats['rows_created']}\n"
                f"  Placeholder-styled products (Shopify cleanup opportunity): "
                f"{stats['placeholder_styled_products']}\n"
                f"  ...of which rescued via Untappd family: {stats['rescued_via_untappd']}"
            ))
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Style similarity refresh failed: {str(e)}"))
            raise
