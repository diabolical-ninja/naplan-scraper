"""Validation and durable storage for My School source snapshots."""

import csv
import hashlib
import io
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from scraper.pages import PAGE_TYPES

CHALLENGE_MARKERS = (
    "checking your browser before accessing the site",
    "visible-turnstile",
    "verify-invisible-challenge",
)


class SnapshotValidationError(ValueError):
    """Raised when a response is not a complete page snapshot."""


def has_cloudflare_challenge(html: str) -> bool:
    """Return whether HTML contains a known Cloudflare challenge marker."""
    lowered_html = html.casefold()
    if any(marker in lowered_html for marker in CHALLENGE_MARKERS):
        return True
    soup = BeautifulSoup(html, "html.parser")
    for container in soup.select(".challenge-container"):
        style = str(container.get("style", "")).replace(" ", "").casefold()
        if "display:none" not in style:
            return True
    return False


def _find_values(value: object, key: str) -> Iterable[object]:
    if isinstance(value, Mapping):
        for item_key, item_value in value.items():
            if item_key.casefold() == key.casefold():
                yield item_value
            yield from _find_values(item_value, key)
    elif isinstance(value, list):
        for item in value:
            yield from _find_values(item, key)


def _page_display_years(payload: Mapping[str, object]) -> List[Mapping[str, object]]:
    for value in _find_values(payload, "PageDisplayYears"):
        if isinstance(value, list):
            return [item for item in value if isinstance(item, Mapping)]
    raise SnapshotValidationError("JSON response does not contain PageDisplayYears")


def _integer(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise ValueError


def discover_years(payload: Mapping[str, object], school_id: int) -> Dict[str, List[int]]:
    """Return available years grouped by the repository's page type names."""
    aspects: Dict[str, set] = {name: set() for name in PAGE_TYPES}
    page_names = {page.aspect.casefold(): name for name, page in PAGE_TYPES.items()}

    for item in _page_display_years(payload):
        aspect = str(item.get("Aspect", "")).casefold()
        page_name = page_names.get(aspect)
        if page_name is None:
            continue
        try:
            if _integer(item["SML_ID"]) != school_id:
                continue
            year = _integer(item["CAL_YR"])
            if year >= PAGE_TYPES[page_name].first_routable_year:
                aspects[page_name].add(year)
        except (KeyError, TypeError, ValueError):
            continue

    return {name: sorted(years, reverse=True) for name, years in aspects.items()}


def _has_data_record(value: object, school_id: int, year: int) -> bool:
    if isinstance(value, Mapping):
        normalized = {str(key).casefold(): item for key, item in value.items()}
        if "sml_id" in normalized and "cal_yr" in normalized:
            try:
                if (
                    _integer(normalized["sml_id"]) == school_id
                    and _integer(normalized["cal_yr"]) == year
                ):
                    return True
            except ValueError:
                pass
        return any(
            _has_data_record(item, school_id, year)
            for key, item in value.items()
            if str(key).casefold() != "pagedisplayyears"
        )
    if isinstance(value, list):
        return any(_has_data_record(item, school_id, year) for item in value)
    return False


def _selected_years(html: str) -> List[int]:
    soup = BeautifulSoup(html, "html.parser")
    selected = soup.select(
        ".chosen-year, [aria-pressed='true'], [aria-current='true'], [aria-current='page']"
    )
    years = []
    for element in selected:
        text = element.get_text(" ", strip=True)
        for token in text.split():
            if len(token) == 4 and token.isdigit():
                years.append(int(token))
    return years


def validate_snapshot(
    html: str,
    payload: Mapping[str, object],
    page_name: str,
    school_id: int,
    year: int,
    final_url: str,
) -> None:
    """Reject challenge, redirect, and incompletely rendered pages."""
    lowered_html = html.casefold()
    if has_cloudflare_challenge(html):
        raise SnapshotValidationError("Cloudflare challenge remains in page")

    page_type = PAGE_TYPES[page_name]
    if not any(marker in lowered_html for marker in page_type.content_markers):
        raise SnapshotValidationError(f"Rendered {page_name} content marker was not found")
    if not _has_data_record(payload, school_id, year):
        raise SnapshotValidationError(
            f"JSON response has no data record for school {school_id}, year {year}"
        )

    expected_path = page_type.year_path.format(school_id=school_id, year=year)
    if urlparse(final_url).path.rstrip("/") != expected_path:
        raise SnapshotValidationError(f"Final URL does not match requested {page_name} page")

    selected_years = _selected_years(html)
    if year not in selected_years:
        raise SnapshotValidationError(
            f"Rendered page selected {selected_years}, not requested year {year}"
        )


def sha256_bytes(content: bytes) -> str:
    """Calculate a stable checksum for archived content."""
    return hashlib.sha256(content).hexdigest()


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}."
    )
    try:
        with os.fdopen(file_descriptor, "wb") as temporary_file:
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def snapshot_directory(output_dir: Path, school_id: int, page_name: str, year: int) -> Path:
    """Return the directory containing one source snapshot."""
    return output_dir / str(school_id) / page_name / str(year)


def write_catalogue(
    output_dir: Path,
    school_id: int,
    years: Mapping[str, Sequence[int]],
) -> Path:
    """Persist a school's discovered year catalogue for offline resume checks."""
    path = output_dir / str(school_id) / "catalogue.json"
    catalogue = {
        "school_id": school_id,
        "discovered_at": datetime.now(timezone.utc).isoformat(),
        "years": {name: list(page_years) for name, page_years in years.items()},
    }
    _atomic_write(
        path,
        (json.dumps(catalogue, ensure_ascii=True, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return path


def read_catalogue(output_dir: Path, school_id: int) -> Optional[Dict[str, List[int]]]:
    """Read and validate a previously discovered school year catalogue."""
    path = output_dir / str(school_id) / "catalogue.json"
    try:
        catalogue = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(catalogue, Mapping) or catalogue.get("school_id") != school_id:
        return None
    raw_years = catalogue.get("years")
    if not isinstance(raw_years, Mapping):
        return None
    if not set(PAGE_TYPES).issubset(raw_years):
        return None

    years: Dict[str, List[int]] = {}
    for page_name in PAGE_TYPES:
        values = raw_years.get(page_name, [])
        if not isinstance(values, list):
            return None
        try:
            years[page_name] = [_integer(value) for value in values]
        except ValueError:
            return None
    return years


def recover_catalogue(output_dir: Path, school_id: int) -> Optional[Dict[str, List[int]]]:
    """Rebuild a missing catalogue from an existing archived JSON response."""
    school_directory = output_dir / str(school_id)
    for response_path in sorted(school_directory.glob("*/*/response.json"), reverse=True):
        try:
            payload = json.loads(response_path.read_text(encoding="utf-8"))
            if not isinstance(payload, Mapping):
                continue
            years = discover_years(payload, school_id)
        except (json.JSONDecodeError, OSError, SnapshotValidationError):
            continue
        if any(years.values()):
            write_catalogue(output_dir, school_id, years)
            return years
    return None


def load_catalogue(output_dir: Path, school_id: int) -> Optional[Dict[str, List[int]]]:
    """Load a catalogue, recovering legacy archives when possible."""
    return read_catalogue(output_dir, school_id) or recover_catalogue(output_dir, school_id)


def archive_progress(
    output_dir: Path,
    school_id: int,
    page_names: Sequence[str],
    selected_years: Optional[Sequence[int]] = None,
) -> Optional[Tuple[int, int]]:
    """Return completed and expected snapshot counts, or None if undiscovered."""
    catalogue = load_catalogue(output_dir, school_id)
    if catalogue is None:
        return None

    expected = []
    for page_name in page_names:
        page_years = catalogue.get(page_name, [])
        if selected_years:
            page_years = [year for year in page_years if year in selected_years]
        expected.extend((page_name, year) for year in page_years)

    completed = sum(
        snapshot_complete(output_dir, school_id, page_name, year) for page_name, year in expected
    )
    return completed, len(expected)


def snapshot_complete(output_dir: Path, school_id: int, page_name: str, year: int) -> bool:
    """Check the completion marker and archived content checksums."""
    directory = snapshot_directory(output_dir, school_id, page_name, year)
    try:
        metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
        html = (directory / "rendered.html").read_bytes()
        payload = (directory / "response.json").read_bytes()
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return False
    if not isinstance(metadata, Mapping):
        return False

    return (
        metadata.get("status") == "complete"
        and metadata.get("school_id") == school_id
        and metadata.get("page_type") == page_name
        and metadata.get("year") == year
        and metadata.get("html_sha256") == sha256_bytes(html)
        and metadata.get("json_sha256") == sha256_bytes(payload)
    )


def read_retry_queue(output_dir: Path) -> Dict[int, str]:
    """Read the persistent school retry queue."""
    path = output_dir / "retry_queue.csv"
    try:
        with path.open(newline="", encoding="utf-8") as queue_file:
            return {
                int(row["school_ids"]): row["error"]
                for row in csv.DictReader(queue_file)
                if row.get("school_ids")
            }
    except (FileNotFoundError, KeyError, OSError, ValueError):
        return {}


def update_retry_queue(
    output_dir: Path,
    attempted_school_ids: Sequence[int],
    failures: Mapping[int, str],
) -> Path:
    """Replace attempted schools in the persistent, deduplicated retry queue."""
    queue = read_retry_queue(output_dir)
    for school_id in attempted_school_ids:
        queue.pop(school_id, None)
    queue.update(failures)

    content = io.StringIO(newline="")
    writer = csv.DictWriter(content, fieldnames=("school_ids", "error"))
    writer.writeheader()
    for school_id, error in sorted(queue.items()):
        writer.writerow({"school_ids": school_id, "error": error})

    path = output_dir / "retry_queue.csv"
    _atomic_write(path, content.getvalue().encode("utf-8"))
    return path


def write_snapshot(
    output_dir: Path,
    school_id: int,
    page_name: str,
    year: int,
    requested_url: str,
    final_url: str,
    response_url: str,
    html: str,
    payload: Mapping[str, object],
) -> Path:
    """Atomically persist source files, writing completion metadata last."""
    directory = snapshot_directory(output_dir, school_id, page_name, year)
    html_bytes = html.encode("utf-8")
    json_bytes = (json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    metadata = {
        "school_id": school_id,
        "page_type": page_name,
        "year": year,
        "requested_url": requested_url,
        "final_url": final_url,
        "response_url": response_url,
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "status": "complete",
        "html_sha256": sha256_bytes(html_bytes),
        "json_sha256": sha256_bytes(json_bytes),
    }

    _atomic_write(directory / "rendered.html", html_bytes)
    _atomic_write(directory / "response.json", json_bytes)
    _atomic_write(
        directory / "metadata.json",
        (json.dumps(metadata, ensure_ascii=True, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return directory


def append_failure(output_dir: Path, record: Mapping[str, object]) -> None:
    """Append a durable, machine-readable failure record."""
    failure_record = dict(record)
    failure_record["failed_at"] = datetime.now(timezone.utc).isoformat()
    path = output_dir / "failures.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as failure_file:
        failure_file.write(json.dumps(failure_record, ensure_ascii=True, sort_keys=True) + "\n")
