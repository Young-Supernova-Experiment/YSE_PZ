"""Preview or apply a single anonymous public archive page."""
from django.core.management.base import BaseCommand, CommandError
from YSE_App.catalog_import import guard
from YSE_App.services.wiserep import run


class Command(BaseCommand):
    help = "Import one public WISeREP spectra page. Preview by default."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--page", type=int, default=0)
        group.add_argument("--public-export", help="Verified public TSV + ASCII ZIP from anonymous search.")
        parser.add_argument("--apply", action="store_true")
        guard.add_argument(parser)

    def handle(self, **opts):
        guard.check(opts, opts["apply"], self.stdout)
        if opts["page"] < 0:
            raise CommandError("Use a nonnegative page.")
        summary = run(apply=opts["apply"], page=opts["page"], local=opts["public_export"])
        self.stdout.write(str(summary))
