"""Download ACARA's current school profile and extract unique school IDs."""

import argparse
import os
import tempfile
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import urlparse
from urllib.request import urlopen

import pandas as pd

SOURCE_URL = (
    "https://dataandreporting.blob.core.windows.net/anrdataportal/"
    "Data-Access-Program/School%20Profile%202025.xlsx"
)
DEFAULT_WORKBOOK = Path("data/School Profile 2025.xlsx")
DEFAULT_OUTPUT = Path("school_ids_2025.csv")
SHEET_NAME = "SchoolProfile 2025"
ID_COLUMN = "ACARA SML ID"


def download_workbook(url: str, destination: Path) -> None:
    """Download a workbook atomically."""
    if urlparse(url).scheme != "https":
        raise ValueError("Workbook URL must use HTTPS")
    destination.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        dir=str(destination.parent), prefix=f".{destination.name}."
    )
    try:
        with urlopen(url, timeout=120) as response, os.fdopen(  # noqa: S310
            file_descriptor, "wb"
        ) as temporary_file:
            while chunk := response.read(1024 * 1024):
                temporary_file.write(chunk)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_name, destination)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def extract_school_ids(school_details: pd.DataFrame) -> pd.DataFrame:
    """Return sorted, unique, valid ACARA school IDs."""
    if ID_COLUMN not in school_details:
        raise ValueError(f"Workbook does not contain required column: {ID_COLUMN}")

    numeric_ids = pd.to_numeric(school_details[ID_COLUMN], errors="raise").dropna()
    if not (numeric_ids % 1 == 0).all() or not (numeric_ids > 0).all():
        raise ValueError("ACARA school IDs must be positive integers")

    school_ids = numeric_ids.astype("int64").drop_duplicates().sort_values()
    return pd.DataFrame({"school_ids": school_ids.reset_index(drop=True)})


def write_school_ids(school_ids: pd.DataFrame, destination: Path) -> None:
    """Write the generated work list atomically."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        dir=str(destination.parent), prefix=f".{destination.name}."
    )
    os.close(file_descriptor)
    try:
        school_ids.to_csv(temporary_name, index=False)
        os.replace(temporary_name, destination)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def build_parser() -> argparse.ArgumentParser:
    """Build the school-list command-line parser."""
    parser = argparse.ArgumentParser(
        description="Download ACARA's 2025 School Profile and extract school IDs."
    )
    parser.add_argument("--workbook", type=Path, default=DEFAULT_WORKBOOK)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Download the official workbook even when a local copy exists",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    """Download the source workbook when needed and write the school-ID CSV."""
    args = build_parser().parse_args(argv)
    if args.refresh or not args.workbook.exists():
        print(f"downloading {SOURCE_URL}")
        download_workbook(SOURCE_URL, args.workbook)
    else:
        print(f"using {args.workbook}")

    school_details = pd.read_excel(args.workbook, sheet_name=SHEET_NAME)
    school_ids = extract_school_ids(school_details)
    write_school_ids(school_ids, args.output)
    print(f"wrote {len(school_ids)} school IDs to {args.output}")


if __name__ == "__main__":
    main()
