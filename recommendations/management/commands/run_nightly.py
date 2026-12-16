"""
Management command that runs the full nightly learning-pipeline chain and
replaces the old dokku cron line of `&&`-joined commands (see app.json).

Why this exists: the old chain was
    sync_shopify && refresh_crowd_stats && sync_order_lines --days 3 &&
    refresh_similarity && refresh_style_similarity && train_like_model
`&&` means the FIRST failure aborts everything after it, and sync_shopify
died nightly on Shopify GraphQL THROTTLED errors (now retried, see
services/shopify_client.py) — so the five downstream steps silently never
ran, night after night. This command instead runs every step
unconditionally, in the same order, and records a NightlyRun row so a
partial night is visible in the admin instead of invisible in a cron log
nobody reads.

Failures do NOT abort the chain on purpose: refresh_crowd_stats,
refresh_similarity, refresh_style_similarity, and train_like_model are all
designed to tolerate a stale upstream step (they recompute from whatever
data already exists in the DB) — that resilience is the whole point of
letting them run even when sync_shopify (or any earlier step) failed.

Ordering constraint: this command must run AFTER ~04:15 UTC, because the
sibling loyalty app exports fresh "Bierhoppen" swipe signals at 04:15 UTC
and train_like_model (the last step) should always train against the
night's freshest signals rather than yesterday's. Hence the app.json cron
schedule is "40 4 * * *" (04:40 UTC), not the old "15 3 * * *".

Exit code: non-zero if any step failed, but only AFTER every step has run
and the NightlyRun row is complete — so dokku cron can flag the run as
failed (e.g. for alerting) without the exit code ever short-circuiting a
later step.
"""

import time

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils import timezone

from recommendations.models import NightlyRun

# (command name, extra args/kwargs for call_command) in execution order.
STEPS = [
    ("sync_shopify", {}),
    ("refresh_crowd_stats", {}),
    ("sync_order_lines", {"days": 3}),
    ("refresh_similarity", {}),
    ("refresh_style_similarity", {}),
    ("train_like_model", {}),
]

# Management command errors can carry long tracebacks/messages; keep the
# stored detail short enough to stay readable in the admin list/changelist.
DETAIL_MAX_LENGTH = 500


class Command(BaseCommand):
    help = "Run the full nightly learning-pipeline chain, tolerating per-step failures"

    def handle(self, *args, **options):
        run = NightlyRun.objects.create()
        any_failed = False

        for step_name, kwargs in STEPS:
            started = time.monotonic()
            try:
                call_command(step_name, **kwargs)
                ok = True
                detail = "ok"
            except Exception as exc:
                ok = False
                any_failed = True
                detail = f"{type(exc).__name__}: {exc}"[:DETAIL_MAX_LENGTH]
                self.stdout.write(self.style.ERROR(f"{step_name} failed: {detail}"))

            seconds = time.monotonic() - started

            run.steps.append({
                "step": step_name,
                "ok": ok,
                "seconds": round(seconds, 2),
                "detail": detail,
            })
            # Save after each step so a hard crash (e.g. OOM, worker kill)
            # mid-run still leaves a usable partial record.
            run.save(update_fields=["steps"])

            status = self.style.SUCCESS("ok") if ok else self.style.ERROR("FAILED")
            self.stdout.write(f"  {step_name}: {status} ({seconds:.1f}s) - {detail}")

        run.finished_at = timezone.now()
        run.success = not any_failed
        run.save(update_fields=["finished_at", "success"])

        if any_failed:
            self.stdout.write(self.style.ERROR(
                "run_nightly: one or more steps failed, see steps above / NightlyRun admin"
            ))
            raise SystemExit(1)

        self.stdout.write(self.style.SUCCESS("run_nightly: all steps completed successfully"))
