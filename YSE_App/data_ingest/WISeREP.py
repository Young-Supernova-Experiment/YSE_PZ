"""Off by default. Fetch at most one public page per scheduled job."""
from django.conf import settings
from django_cron import CronJobBase, Schedule
from YSE_App.data_ingest.Sharing_Jobs import _queue_once


class CheckWISeREP(CronJobBase):
    schedule = Schedule(run_every_mins=360)
    code = "YSE_App.data_ingest.WISeREP.CheckWISeREP"

    def do(self):
        if not settings.WISEREP_CRON_ENABLED:
            return "disabled"
        from YSE_App.services.wiserep import KIND
        return "queued" if _queue_once(KIND, {}) else "already active"
