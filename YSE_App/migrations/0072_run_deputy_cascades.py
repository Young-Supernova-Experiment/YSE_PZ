"""Allow older deployments to delete runs and accounts."""
from django.db import migrations
from YSE_App.common import fk_on_delete as fk

KEYS = (
    ("YSE_App_rundeputy", "resource_id", "YSE_App_classicalresource", fk.CASCADE),
    ("YSE_App_rundeputy", "user_id", "auth_user", fk.CASCADE),
)


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("YSE_App", "0071_run_deputy")]
    operations = [
        # shared-db-safe: only adds database cascade rules to foreign keys of the new RunDeputy table.
        migrations.RunPython(fk.forwards(KEYS), fk.backwards(KEYS)),
    ]
