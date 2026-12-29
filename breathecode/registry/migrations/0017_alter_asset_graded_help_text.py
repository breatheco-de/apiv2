from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("registry", "0016_assetskill"),
    ]

    operations = [
        migrations.AlterField(
            model_name="asset",
            name="graded",
            field=models.BooleanField(
                db_index=True,
                default=False,
                help_text=(
                    "Legacy asset flag. All assets are graded with AI and telemetry scores are always calculated. "
                    "When true, it only controls whether a LearnPack session may update the student task."
                ),
            ),
        ),
    ]
