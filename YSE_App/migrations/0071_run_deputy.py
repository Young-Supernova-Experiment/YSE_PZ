"""New table only. Existing runs and allocations are unchanged."""
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("YSE_App", "0070_spectrum_phase_fk_on_delete"),
    ]
    operations = [
        migrations.CreateModel(
            name="RunDeputy",
            fields=[
                ("id", models.AutoField(primary_key=True, serialize=False, auto_created=True, verbose_name="ID")),
                ("resource", models.ForeignKey(on_delete=models.CASCADE, related_name="run_deputies",
                                               to="YSE_App.classicalresource")),
                ("user", models.ForeignKey(on_delete=models.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={"unique_together": {("resource", "user")}},
        )
    ]
