from django.db import migrations

SLUG = "founders-pilot"


def create(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    Plan.objects.update_or_create(slug=SLUG, defaults={
        # Starter-level services (rank 1), 3 tasks, free; never listed for sale (price 0).
        "name": "Founders Pilot", "rank": 1, "monthly_task_allowance": 3, "legal_review_allowance": 0,
        "price_minor": 0, "price_usd_minor": 0, "price_year_minor": 0, "currency": "NGN", "is_active": True,
    })


def remove(apps, schema_editor):
    Plan = apps.get_model("billing", "Plan")
    Plan.objects.filter(slug=SLUG, subscriptions__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [("billing", "0007_plan_yearly_price")]
    operations = [migrations.RunPython(create, remove)]
