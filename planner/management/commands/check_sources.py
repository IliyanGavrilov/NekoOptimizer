from datetime import date

from django.core.management.base import BaseCommand

from neko.gachadata import load_events, load_pools, load_series, load_titles
from neko.guidedata import load_guide
from neko.health import guide_problems, schedule_problems, tier_problems, title_problems
from neko.region import CODES
from neko.tierdata import load_tiers


class Command(BaseCommand):
    help = "List every data source whose committed data looks empty or frozen."

    def handle(self, *args, **options):
        today = date.today()
        problems = []
        for region in CODES:
            events = load_events(region)
            problems += schedule_problems(region, events, today)
            problems += title_problems(
                region, events, load_pools(region), load_titles(region), load_series(region), today
            )
        problems += tier_problems(load_tiers()) + guide_problems(load_guide())
        for problem in problems:
            self.stdout.write(problem)
