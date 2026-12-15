"""
Management command to (re)train the global like-model (stage 3 of the
learning pipeline) from SwipeSignal.

Usage:
    python manage.py train_like_model

Chained nightly at the END of the dokku cron line (see app.json), after
refresh_crowd_stats/refresh_similarity/refresh_style_similarity, so it
always trains against the night's freshly refreshed signal data.
"""

from django.core.management.base import BaseCommand
from recommendations.services.like_model import train_like_model


class Command(BaseCommand):
    help = "Train the global like-model from SwipeSignal (stage 3 of the learning pipeline)"

    def handle(self, *args, **options):
        self.stdout.write("Training like-model...")

        try:
            result = train_like_model()

            if not result.get("trained"):
                self.stdout.write(self.style.WARNING(
                    f"Training skipped: {result.get('reason')}"
                ))
                return

            metrics = result["metrics"]
            status = "ACTIVE" if result["active"] else "inactive (quality gates not met)"
            self.stdout.write(self.style.SUCCESS(
                f"Like-model trained!\n"
                f"  Version: {result['version']} [{status}]\n"
                f"  n_train: {result['n_train']}\n"
                f"  AUC: {metrics['auc']}\n"
                f"  Accuracy: {metrics['accuracy']}\n"
                f"  Like rate: {metrics['like_rate']}\n"
                f"  Purchase hit rate: {metrics['purchase_hit_rate']} "
                f"(n_eval_users={metrics['n_eval_users']})"
            ))
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Like-model training failed: {str(e)}"))
            raise
