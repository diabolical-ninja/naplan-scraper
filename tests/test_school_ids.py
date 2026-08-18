"""Tests for extracting school IDs from ACARA's profile data."""

import unittest

import pandas as pd

from scraper.generate_school_ids import extract_school_ids


class SchoolIdTests(unittest.TestCase):
    """Validate normalization of the official identifier column."""

    def test_extracts_sorted_unique_integer_ids(self) -> None:
        """Deduplicate and sort IDs without retaining spreadsheet indexes."""
        source = pd.DataFrame({"ACARA SML ID": [44513.0, 44461.0, 44513.0]})
        result = extract_school_ids(source)

        self.assertEqual(result.to_dict("list"), {"school_ids": [44461, 44513]})

    def test_rejects_missing_id_column(self) -> None:
        """Fail clearly when ACARA changes the workbook schema."""
        with self.assertRaisesRegex(ValueError, "ACARA SML ID"):
            extract_school_ids(pd.DataFrame({"School ID": [44513]}))


if __name__ == "__main__":
    unittest.main()
