"""Tests for snapshot discovery, validation, and persistence."""

import json
import tempfile
import unittest
from pathlib import Path
from typing import Type

from scraper.archive import (
    SnapshotValidationError,
    archive_progress,
    discover_years,
    has_cloudflare_challenge,
    load_catalogue,
    read_catalogue,
    read_retry_queue,
    snapshot_complete,
    update_retry_queue,
    validate_snapshot,
    write_catalogue,
    write_snapshot,
)

FIXTURES = Path(__file__).parent / "fixtures"


class ArchiveTests(unittest.TestCase):
    """Exercise behavior that does not require a live browser."""

    @classmethod
    def setUpClass(cls: Type["ArchiveTests"]) -> None:
        """Load shared source fixtures."""
        cls.payload = json.loads((FIXTURES / "page_display_years.json").read_text(encoding="utf-8"))
        cls.html = (FIXTURES / "rendered_results.html").read_text(encoding="utf-8")

    def test_discovers_years_by_aspect(self) -> None:
        """Group only known aspects and sort each year list."""
        self.assertEqual(
            discover_years(self.payload, 44513),
            {
                "profile": [2025, 2024],
                "results": [2021, 2019],
                "attendance": [2024],
                "finances": [2023],
            },
        )

    def test_validates_complete_snapshot(self) -> None:
        """Accept a page with matching source and rendered state."""
        validate_snapshot(
            self.html,
            self.payload,
            "results",
            44513,
            2021,
            "https://www.myschool.edu.au/school/44513/naplan/results/2021",
        )

    def test_discovery_ignores_other_schools(self) -> None:
        """Do not schedule years advertised only for another school."""
        payload = json.loads(json.dumps(self.payload))
        payload["response"]["PageDisplayYears"].append(
            {"Aspect": "Finance", "SML_ID": 99999, "CAL_YR": 2024}
        )
        self.assertEqual(discover_years(payload, 44513)["finances"], [2023])

    def test_rejects_year_present_only_in_display_metadata(self) -> None:
        """Require a matching data record outside PageDisplayYears."""
        with self.assertRaisesRegex(SnapshotValidationError, "no data record"):
            validate_snapshot(
                self.html.replace(">2021</button>", ">2019</button>"),
                self.payload,
                "results",
                44513,
                2019,
                "https://www.myschool.edu.au/school/44513/naplan/results/2019",
            )

    def test_rejects_challenge_page(self) -> None:
        """Never archive Cloudflare interstitials as source pages."""
        challenged = self.html.replace(
            "<body>", "<body><div id='visible-turnstile'>Checking your browser</div>"
        )
        with self.assertRaisesRegex(SnapshotValidationError, "Cloudflare challenge"):
            validate_snapshot(
                challenged,
                self.payload,
                "results",
                44513,
                2021,
                "https://www.myschool.edu.au/school/44513/naplan/results/2021",
            )

    def test_ignores_hidden_challenge_template(self) -> None:
        """Do not reject normal pages that retain My School's hidden widget template."""
        hidden = "<div class='challenge-container' style='display: none'></div>"
        self.assertFalse(has_cloudflare_challenge(self.html + hidden))

    def test_rejects_wrong_selected_year(self) -> None:
        """Reject a rendered year that differs from the requested year."""
        wrong_year = self.html.replace(">2021</button>", ">2019</button>")
        with self.assertRaisesRegex(SnapshotValidationError, "not requested year"):
            validate_snapshot(
                wrong_year,
                self.payload,
                "results",
                44513,
                2021,
                "https://www.myschool.edu.au/school/44513/naplan/results/2021",
            )

    def test_metadata_marks_only_untampered_snapshot_complete(self) -> None:
        """Use metadata checksums as the resumability completion marker."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory)
            directory = write_snapshot(
                output,
                44513,
                "results",
                2021,
                "https://www.myschool.edu.au/school/44513/naplan/results/2021",
                "https://www.myschool.edu.au/school/44513/naplan/results/2021",
                "https://www.myschool.edu.au/results.json?year=2021",
                self.html,
                self.payload,
            )
            self.assertTrue(snapshot_complete(output, 44513, "results", 2021))

            metadata_path = directory / "metadata.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            metadata["school_id"] = 99999
            metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
            self.assertFalse(snapshot_complete(output, 44513, "results", 2021))

            metadata["school_id"] = 44513
            metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

            (directory / "rendered.html").write_text("tampered", encoding="utf-8")
            self.assertFalse(snapshot_complete(output, 44513, "results", 2021))

    def test_catalogue_tracks_partial_and_complete_school(self) -> None:
        """Calculate aggregate progress from expected checksummed snapshots."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory)
            years = {
                "profile": [],
                "results": [2021],
                "attendance": [],
                "finances": [],
            }
            write_catalogue(output, 44513, years)

            self.assertEqual(read_catalogue(output, 44513), years)
            self.assertEqual(archive_progress(output, 44513, ["results"]), (0, 1))

            write_snapshot(
                output,
                44513,
                "results",
                2021,
                "https://www.myschool.edu.au/school/44513/naplan/results/2021",
                "https://www.myschool.edu.au/school/44513/naplan/results/2021",
                "https://www.myschool.edu.au/results.json?year=2021",
                self.html,
                self.payload,
            )
            self.assertEqual(archive_progress(output, 44513, ["results"]), (1, 1))

            catalogue_path = output / "44513" / "catalogue.json"
            catalogue = json.loads(catalogue_path.read_text(encoding="utf-8"))
            del catalogue["years"]["finances"]
            catalogue_path.write_text(json.dumps(catalogue), encoding="utf-8")
            self.assertIsNone(read_catalogue(output, 44513))

    def test_recovers_catalogue_from_legacy_snapshot(self) -> None:
        """Backfill catalogue tracking without another web request."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory)
            write_snapshot(
                output,
                44513,
                "results",
                2021,
                "https://www.myschool.edu.au/school/44513/naplan/results/2021",
                "https://www.myschool.edu.au/school/44513/naplan/results/2021",
                "https://www.myschool.edu.au/results.json?year=2021",
                self.html,
                self.payload,
            )

            self.assertIsNone(read_catalogue(output, 44513))
            self.assertEqual(load_catalogue(output, 44513)["results"], [2021, 2019])
            self.assertTrue((output / "44513" / "catalogue.json").exists())

    def test_retry_queue_replaces_attempted_schools_and_preserves_others(self) -> None:
        """Keep one deduplicated retry record per incomplete school."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory)
            update_retry_queue(output, [44513, 44461], {44513: "challenge"})
            update_retry_queue(output, [44513, 40004], {40004: "incomplete snapshots: 1/45"})

            self.assertEqual(
                read_retry_queue(output),
                {40004: "incomplete snapshots: 1/45"},
            )


if __name__ == "__main__":
    unittest.main()
