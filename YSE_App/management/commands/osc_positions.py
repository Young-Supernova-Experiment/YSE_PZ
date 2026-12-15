"""Make a separate public coordinate supplement. No database writes."""
import json
from django.core.management.base import BaseCommand, CommandError

from YSE_App.catalog_import import positions, tns_public
from YSE_App.services.ned import NEDClient, NEDError


class Command(BaseCommand):
    help = 'Resolve one public OSC name per line against NED, then the frozen TNS file.'

    def add_arguments(self, parser):
        parser.add_argument('names')
        parser.add_argument('--cache', required=True)
        parser.add_argument('--tns-file', required=True)
        parser.add_argument('--output', required=True)

    def handle(self, *args, **opts):
        with open(opts['names'], encoding='utf-8') as handle:
            names = list(dict.fromkeys(line.strip() for line in handle if line.strip()))
        objects = tns_public.PublicObjects.load(opts['tns_file'])
        try:
            rows = positions.collect(names, opts['cache'], NEDClient(), objects)
        except NEDError as exc:
            raise CommandError('NED lookup stopped. Resume with the same cache. %s' % exc) from exc
        with open(opts['output'], 'x', encoding='utf-8') as handle:
            json.dump(rows, handle, indent=2, sort_keys=True)
        self.stdout.write('%d names, %d positions for review' % (len(names), len(rows)))
