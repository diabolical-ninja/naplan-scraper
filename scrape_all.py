"""Archive all schools listed in the repository's school ID CSV."""

from scraper.acquire import cli


if __name__ == "__main__":
    cli(["--school-ids-file", "school_ids_2025.csv"])
