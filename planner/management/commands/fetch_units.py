import json
from pathlib import Path

from django.core.management.base import CommandError

from neko.bcdata import (
    catalogue_from_tarball,
    catalogue_records,
    download_catalogue,
    units_path,
    version_path,
)
from neko.bcinfo import download_units, fill_forms
from neko.health import unit_count_problems
from planner.management.base import RegionCommand


class Command(RegionCommand):
    help = (
        "Fetch the latest unit catalogue from the live BCData mirror into units.json, "
        "with the units and forms it hasn't caught up on yet from battlecatsinfo."
    )

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("--tarball", help="Use a downloaded BCData tarball instead.")
        parser.add_argument(
            "--game-version", help="The tarball's game version, noted for the site's footer."
        )

    def handle(self, *args, **options):
        region = options["region"]
        if options["tarball"]:
            path = Path(options["tarball"])
            version = options["game_version"] or path.name
            catalogue = catalogue_from_tarball(path.read_bytes(), region)
        else:
            version, catalogue = download_catalogue(region)
        filled = fill_forms(catalogue, download_units(region))
        added = len(filled) - len(catalogue)
        records = catalogue_records(filled)
        target = units_path(region)
        if target.exists():
            committed = len(json.loads(target.read_text(encoding="utf-8")))
            if problems := unit_count_problems(region, committed, len(records)):
                raise CommandError(f"{problems[0]} Kept the committed catalogue.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
        if not options["tarball"] or options["game_version"]:
            version_path(region).write_text(f"{version}\n", encoding="utf-8")

        self.stdout.write(
            self.style.SUCCESS(
                f"Wrote {len(records)} units (game {version}, {added} from battlecatsinfo) "
                f"to {target}."
            )
        )
