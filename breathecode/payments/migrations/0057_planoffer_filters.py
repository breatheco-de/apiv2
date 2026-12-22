from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0056_planfinancing_created_by_admin"),
    ]

    operations = [
        migrations.AddField(
            model_name="planoffer",
            name="filters",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text="Optional audience filters with countries/cohorts in and not_in lists",
            ),
        ),
    ]
