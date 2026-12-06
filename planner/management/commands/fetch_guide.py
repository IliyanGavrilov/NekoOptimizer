import urllib.error

from django.core.management.base import BaseCommand, CommandError

from neko.bcdata import load_records
from neko.guidedata import GUIDE_PATH, load_guide, missing_units, refresh
from neko.region import DEFAULT_REGION

# Attempts while the guide lacks units, five minutes apart; with none missing, one will do.
_PATIENT_ATTEMPTS = 4


class Command(BaseCommand):
    help = "Fetch the in-game Cat Guide order per region from the wiki into guide_order.json."

    def handle(self, *args, **options):
        missing = missing_units(load_guide(), load_records(DEFAULT_REGION))
        try:
            report = refresh(_PATIENT_ATTEMPTS if missing else 1)
        except urllib.error.HTTPError as error:
            if missing:
                raise CommandError(
                    f"The wiki refused every attempt ({error}), and the guide has no place for: "
                    f"{', '.join(missing)}."
                ) from error
            self.stdout.write(
                self.style.WARNING(
                    f"The wiki refused the fetch ({error}); "
                    "the committed guide is complete, so it stays."
                )
            )
            return

        for region, (count, unmatched) in report.items():
            self.stdout.write(self.style.SUCCESS(f"{region}: {count} units resolved."))
            if unmatched:
                self.stdout.write(f"{region}: unmatched: {', '.join(unmatched)}")
        self.stdout.write(self.style.SUCCESS(f"Wrote {GUIDE_PATH}."))
