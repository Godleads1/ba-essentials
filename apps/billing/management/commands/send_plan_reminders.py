from django.core.management.base import BaseCommand

from apps.billing import plan_reminders


class Command(BaseCommand):
    help = "Queue the 'finish signing up' emails for businesses that never started a plan. Safe to re-run."

    def handle(self, *args, **options):
        self.stdout.write(f"Plan reminders: {plan_reminders.send_due()}")
