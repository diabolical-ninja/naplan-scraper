"""My School page definitions used by the acquisition pipeline."""

from dataclasses import dataclass
from typing import Dict, Tuple


@dataclass(frozen=True)
class PageType:
    """Describe one archiveable My School page type."""

    name: str
    aspect: str
    landing_path: str
    year_path: str
    response_fragment: str
    content_markers: Tuple[str, ...]
    first_routable_year: int

    def landing_url(self, base_url: str, school_id: int) -> str:
        """Build the page URL used for initial year discovery."""
        return base_url + self.landing_path.format(school_id=school_id)

    def year_url(self, base_url: str, school_id: int, year: int) -> str:
        """Build the canonical URL for a specific school year."""
        return base_url + self.year_path.format(school_id=school_id, year=year)


PAGE_TYPES: Dict[str, PageType] = {
    "profile": PageType(
        name="profile",
        aspect="Profile",
        landing_path="/school/{school_id}",
        year_path="/school/{school_id}/profile/{year}",
        response_fragment="school_profile.json",
        content_markers=("school facts", "school profile", "school sector"),
        first_routable_year=2014,
    ),
    "results": PageType(
        name="results",
        aspect="NAPLAN",
        landing_path="/school/{school_id}/naplan/results",
        year_path="/school/{school_id}/naplan/results/{year}",
        response_fragment="result_naplan.json",
        content_markers=("student results", "naplan participation"),
        first_routable_year=2014,
    ),
    "attendance": PageType(
        name="attendance",
        aspect="Attendance",
        landing_path="/school/{school_id}/attendance",
        year_path="/school/{school_id}/attendance/{year}",
        response_fragment="school_attendance.json",
        content_markers=("student attendance", "attendance rate", "attendance level"),
        first_routable_year=2014,
    ),
    "finances": PageType(
        name="finances",
        aspect="Finance",
        landing_path="/school/{school_id}/finances",
        year_path="/school/{school_id}/finances/{year}",
        response_fragment="school_finance.json",
        content_markers=("school-finances", "recurrent income", "capital expenditure"),
        first_routable_year=2014,
    ),
}
