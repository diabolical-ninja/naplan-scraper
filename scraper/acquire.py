"""Download validated, rendered My School pages and their backing JSON."""

import argparse
import asyncio
import csv
import json
import logging
import random
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, TypeVar
from urllib.parse import parse_qs, urlparse

from patchright.async_api import (
    Error as PatchrightError,
    TimeoutError as PatchrightTimeoutError,
    async_playwright as async_patchright,
)
from playwright.async_api import (
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Response,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright as async_playwright,
)
from playwright_captcha import CaptchaType, ClickSolver, FrameworkType
from playwright_captcha.utils.exceptions import CaptchaDetectionError, CaptchaSolvingError

from scraper.archive import (
    SnapshotValidationError,
    archive_progress,
    append_failure,
    discover_years,
    has_cloudflare_challenge,
    load_catalogue,
    snapshot_complete,
    update_retry_queue,
    validate_snapshot,
    write_catalogue,
    write_snapshot,
)
from scraper.pages import PAGE_TYPES, PageType

BASE_URL = "https://www.myschool.edu.au"
T = TypeVar("T")
JITTER = random.SystemRandom()
BROWSER_ERRORS = (PlaywrightError, PatchrightError)
BROWSER_TIMEOUTS = (PlaywrightTimeoutError, PatchrightTimeoutError)


class AcquisitionError(RuntimeError):
    """Raised when a page cannot be acquired safely."""


class ChallengeError(AcquisitionError):
    """Raised when Cloudflare verification requires intervention."""

    def __init__(self, message: str) -> None:
        """Initialize an unrecorded challenge failure."""
        super().__init__(message)
        self.recorded = False


class IncompleteRunError(RuntimeError):
    """Raised after a batch finishes with schools still requiring retries."""


def _is_data_response(
    response: Response,
    page_type: PageType,
    school_id: int,
    year: Optional[int],
) -> bool:
    parsed = urlparse(response.url)
    query = parse_qs(parsed.query)
    return (
        page_type.response_fragment in parsed.path
        and 200 <= response.status < 300
        and query.get("sml_id") == [str(school_id)]
        and (year is None or query.get("year") == [str(year)])
    )


async def _accept_terms(page: Page) -> None:
    accept_button = page.locator("#mainFormAcceptance button.accept")
    if await accept_button.count() and await accept_button.is_visible():
        checkbox = page.locator("#checkBoxTou")
        try:
            await checkbox.evaluate("element => element.click()")
            await accept_button.click()
        except BROWSER_ERRORS as error:
            raise AcquisitionError(
                f"Could not operate the terms acceptance controls: {error}"
            ) from error


async def _try_local_challenge_solver(
    page: Page,
    captcha_solver: Optional[ClickSolver],
) -> None:
    html = await page.content()
    if captcha_solver is None or not has_cloudflare_challenge(html):
        return

    await page.wait_for_timeout(5000)
    html = await page.content()
    if not has_cloudflare_challenge(html):
        print("Cloudflare challenge cleared automatically", flush=True)
        return

    captcha_type = (
        CaptchaType.CLOUDFLARE_TURNSTILE
        if "cf-turnstile" in html.casefold()
        else CaptchaType.CLOUDFLARE_INTERSTITIAL
    )
    print(f"Cloudflare challenge detected; trying local {captcha_type.value} solver", flush=True)
    try:
        await captcha_solver.solve_captcha(
            captcha_container=page,
            captcha_type=captcha_type,
            solve_click_delay=5,
            wait_checkbox_attempts=5,
            wait_checkbox_delay=2,
            checkbox_click_attempts=2,
        )
        verify_button = page.locator("#verify-btn")
        if await verify_button.count() and await verify_button.is_visible():
            await verify_button.click(timeout=10000)
    except (CaptchaDetectionError, CaptchaSolvingError, *BROWSER_ERRORS) as error:
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=10000)
        except BROWSER_ERRORS:
            pass
        await page.wait_for_timeout(3000)
        if not has_cloudflare_challenge(await page.content()):
            print("Cloudflare challenge cleared during solver navigation", flush=True)
            return
        raise ChallengeError(f"Local click solver failed: {error}") from error


async def _wait_for_access_gate(page: Page, timeout_ms: int = 30000) -> None:
    """Wait for Cloudflare to display its asynchronous fallback challenge."""
    try:
        await page.wait_for_function(
            """() => {
                const challenge = document.querySelector('.challenge-container');
                const visible = element => element && element.getClientRects().length > 0;
                return visible(challenge);
            }""",
            timeout=timeout_ms,
        )
    except BROWSER_TIMEOUTS:
        pass


async def _handle_response_timeout(
    page: Page,
    page_type: PageType,
    url: str,
    timeout_ms: int,
    school_id: int,
    year: Optional[int],
    captcha_solver: Optional[ClickSolver],
    allow_challenge_retry: bool,
    error: Exception,
) -> Tuple[Response, Mapping[str, object]]:
    if not has_cloudflare_challenge(await page.content()):
        raise AcquisitionError(f"Timed out waiting for {page_type.name} JSON response") from error
    if captcha_solver is not None and allow_challenge_retry:
        await _try_local_challenge_solver(page, captcha_solver)
        await _accept_terms(page)
        return await _load_page_payload(
            page,
            page_type,
            url,
            timeout_ms,
            school_id,
            year,
            captcha_solver,
            allow_challenge_retry=False,
        )
    raise ChallengeError(
        "Cloudflare verification did not complete; rerun headed and complete it manually"
    ) from error


async def _load_page_payload(
    page: Page,
    page_type: PageType,
    url: str,
    timeout_ms: int,
    school_id: int,
    year: Optional[int] = None,
    captcha_solver: Optional[ClickSolver] = None,
    allow_challenge_retry: bool = True,
) -> Tuple[Response, Mapping[str, object]]:
    try:
        async with page.expect_response(
            lambda response: _is_data_response(response, page_type, school_id, year),
            timeout=timeout_ms,
        ) as response_info:
            navigation = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            if not response_info.is_done():
                await _wait_for_access_gate(page)
            await _try_local_challenge_solver(page, captcha_solver)
            await _accept_terms(page)
        response = await response_info.value
    except BROWSER_TIMEOUTS as error:
        return await _handle_response_timeout(
            page,
            page_type,
            url,
            timeout_ms,
            school_id,
            year,
            captcha_solver,
            allow_challenge_retry,
            error,
        )
    except BROWSER_ERRORS as error:
        raise AcquisitionError(f"Navigation failed for {url}: {error}") from error

    if navigation is not None and navigation.status >= 400:
        raise AcquisitionError(f"Page navigation returned HTTP {navigation.status}")
    if response.status >= 400:
        raise AcquisitionError(f"JSON response returned HTTP {response.status}")

    try:
        payload = await response.json()
    except (*BROWSER_ERRORS, json.JSONDecodeError, ValueError) as error:
        raise AcquisitionError("Page response was not valid JSON") from error
    if not isinstance(payload, Mapping):
        raise AcquisitionError("Page response JSON was not an object")

    try:
        await _accept_terms(page)
    except BROWSER_ERRORS as error:
        raise AcquisitionError("Could not complete the terms prompt") from error
    return response, payload


async def _wait_for_render(page: Page, page_type: PageType, year: int, timeout_ms: int) -> None:
    markers = list(page_type.content_markers)
    try:
        await page.wait_for_function(
            r"""state => {
                const text = document.body.innerText.toLowerCase();
                const hasContent = state.markers.some(marker => text.includes(marker));
                const selected = document.querySelectorAll(
                    ".chosen-year, [aria-pressed='true'], " +
                    "[aria-current='true'], [aria-current='page']"
                );
                const hasYear = Array.from(selected).some(
                    element => element.textContent.trim().split(/\s+/).includes(String(state.year))
                );
                return hasContent && hasYear;
            }""",
            arg={"markers": markers, "year": year},
            timeout=timeout_ms,
        )
    except BROWSER_TIMEOUTS as error:
        html = await page.content()
        if has_cloudflare_challenge(html):
            raise ChallengeError(
                "Cloudflare verification interrupted page rendering; rerun headed"
            ) from error
        raise AcquisitionError(
            f"Timed out waiting for rendered {page_type.name} content"
        ) from error


async def _discover_school_years(
    page: Page,
    school_id: int,
    timeout_ms: int,
    captcha_solver: Optional[ClickSolver],
) -> Dict[str, List[int]]:
    profile = PAGE_TYPES["profile"]
    _, payload = await _load_page_payload(
        page,
        profile,
        profile.landing_url(BASE_URL, school_id),
        timeout_ms,
        school_id,
        captcha_solver=captcha_solver,
    )
    return discover_years(payload, school_id)


async def _download_snapshot(
    page: Page,
    output_dir: Path,
    school_id: int,
    page_type: PageType,
    year: int,
    timeout_ms: int,
    captcha_solver: Optional[ClickSolver],
) -> Path:
    requested_url = page_type.year_url(BASE_URL, school_id, year)
    response, payload = await _load_page_payload(
        page,
        page_type,
        requested_url,
        timeout_ms,
        school_id,
        year,
        captcha_solver,
    )
    await _wait_for_render(page, page_type, year, timeout_ms)
    html = await page.content()
    validate_snapshot(html, payload, page_type.name, school_id, year, page.url)
    return write_snapshot(
        output_dir=output_dir,
        school_id=school_id,
        page_name=page_type.name,
        year=year,
        requested_url=requested_url,
        final_url=page.url,
        response_url=response.url,
        html=html,
        payload=payload,
    )


async def _with_retries(
    operation: Callable[[], Awaitable[T]],
    max_retries: int,
    delay_seconds: float,
) -> T:
    for attempt in range(max_retries + 1):
        try:
            return await operation()
        except ChallengeError:
            raise
        except (AcquisitionError, SnapshotValidationError):
            if attempt == max_retries:
                raise
            backoff = delay_seconds * (2**attempt) + JITTER.uniform(0, delay_seconds)
            await asyncio.sleep(backoff)
    raise AssertionError("retry loop exited unexpectedly")


async def _save_failure_artifacts(
    page: Page,
    output_dir: Path,
    school_id: int,
    page_name: str = "discovery",
    year: Optional[int] = None,
) -> None:
    """Save the latest failed browser state away from successful snapshots."""
    directory = output_dir / "failure-artifacts" / str(school_id) / page_name
    if year is not None:
        directory /= str(year)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        (directory / "page.html").write_text(await page.content(), encoding="utf-8")
        await page.screenshot(path=directory / "page.png", full_page=True)
    except BROWSER_ERRORS:
        pass


async def download_school(
    page: Page,
    school_id: int,
    output_dir: Path,
    page_names: Sequence[str],
    timeout_ms: int,
    max_retries: int,
    delay_seconds: float,
    overwrite: bool,
    selected_years: Optional[Sequence[int]] = None,
    refresh_catalogue: bool = False,
    captcha_solver: Optional[ClickSolver] = None,
) -> None:
    """Discover and archive every requested, available page for one school."""
    failed_snapshots = []
    years = None if refresh_catalogue else load_catalogue(output_dir, school_id)
    if years is None:
        print(f"discover {school_id}", flush=True)
        years = await _with_retries(
            lambda: _discover_school_years(page, school_id, timeout_ms, captcha_solver),
            max_retries,
            delay_seconds,
        )
        write_catalogue(output_dir, school_id, years)
    else:
        print(f"resume {school_id} from saved catalogue", flush=True)

    for page_name in page_names:
        page_type = PAGE_TYPES[page_name]
        available_years = years.get(page_name, [])
        if selected_years:
            available_years = [year for year in available_years if year in selected_years]

        for year in available_years:
            if not overwrite and snapshot_complete(output_dir, school_id, page_name, year):
                print(f"skip {school_id} {page_name} {year}", flush=True)
                continue
            print(f"fetch {school_id} {page_name} {year}", flush=True)
            if delay_seconds:
                await asyncio.sleep(delay_seconds + JITTER.uniform(0, delay_seconds))
            try:
                directory = await _with_retries(
                    lambda page_type=page_type, year=year: _download_snapshot(
                        page,
                        output_dir,
                        school_id,
                        page_type,
                        year,
                        timeout_ms,
                        captcha_solver,
                    ),
                    max_retries,
                    delay_seconds,
                )
                print(f"saved {school_id} {page_name} {year}: {directory}", flush=True)
            except (AcquisitionError, SnapshotValidationError) as error:
                append_failure(
                    output_dir,
                    {
                        "school_id": school_id,
                        "page_type": page_name,
                        "year": year,
                        "error_type": type(error).__name__,
                        "error": str(error),
                    },
                )
                await _save_failure_artifacts(page, output_dir, school_id, page_name, year)
                print(f"failed {school_id} {page_name} {year}: {error}", flush=True)
                if isinstance(error, ChallengeError):
                    error.recorded = True
                    raise
                failed_snapshots.append(f"{page_name}/{year}: {error}")

    if failed_snapshots:
        raise AcquisitionError(
            f"{len(failed_snapshots)} snapshot(s) failed: " + "; ".join(failed_snapshots)
        )


def _read_school_ids(path: Path) -> List[int]:
    with path.open(newline="", encoding="utf-8-sig") as school_file:
        rows = list(csv.DictReader(school_file))
    if not rows:
        return []
    if "school_ids" in rows[0]:
        field = "school_ids"
    elif "ACARA SML ID" in rows[0]:
        field = "ACARA SML ID"
    else:
        raise ValueError("School CSV must contain 'school_ids' or 'ACARA SML ID'")
    return [int(row[field]) for row in rows if row.get(field)]


def build_parser() -> argparse.ArgumentParser:
    """Build the downloader command-line parser."""
    parser = argparse.ArgumentParser(
        description="Archive rendered My School HTML and its backing JSON by available year."
    )
    parser.add_argument("school_ids", nargs="*", type=int, help="ACARA school IDs")
    parser.add_argument("--school-ids-file", type=Path, help="CSV containing school IDs")
    parser.add_argument(
        "--page-type",
        action="append",
        choices=tuple(PAGE_TYPES),
        dest="page_types",
        help="Page type to download; repeat to select multiple (default: all)",
    )
    parser.add_argument("--output", type=Path, default=Path("data/raw"))
    parser.add_argument("--profile-dir", type=Path, default=Path("data/browser-profile"))
    parser.add_argument(
        "--browser-backend",
        choices=("patchright", "playwright"),
        default="patchright",
        help="Browser automation backend (default: patchright)",
    )
    browser_mode = parser.add_mutually_exclusive_group()
    browser_mode.add_argument(
        "--headless",
        action="store_true",
        dest="headless",
        help="Run without a visible browser (default)",
    )
    browser_mode.add_argument(
        "--headed",
        action="store_false",
        dest="headless",
        help="Show the browser for manual verification",
    )
    parser.set_defaults(headless=True)
    parser.add_argument("--overwrite", action="store_true")
    captcha_mode = parser.add_mutually_exclusive_group()
    captcha_mode.add_argument(
        "--captcha-solver",
        action="store_true",
        dest="solve_captchas",
        help="Try the experimental local Cloudflare click solver",
    )
    captcha_mode.add_argument(
        "--no-captcha-solver",
        action="store_false",
        dest="solve_captchas",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--captcha-attempts",
        type=int,
        default=2,
        help="Local click-solver attempts per challenge",
    )
    parser.add_argument(
        "--captcha-delay",
        type=int,
        default=5,
        help="Seconds between local click-solver attempts",
    )
    parser.set_defaults(solve_captchas=False)
    parser.add_argument(
        "--refresh-catalogue",
        action="store_true",
        help="Rediscover available years before resuming",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Report local completion without launching a browser",
    )
    parser.add_argument(
        "--year",
        action="append",
        type=int,
        dest="years",
        help="Available year to download; repeat to select multiple (default: all)",
    )
    parser.add_argument("--delay", type=float, default=2.0, help="Base inter-request delay")
    parser.add_argument("--max-retries", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=60.0, help="Page timeout in seconds")
    return parser


def _report_status(
    output_dir: Path,
    school_ids: Sequence[int],
    page_names: Sequence[str],
    selected_years: Optional[Sequence[int]],
) -> None:
    summary = {"complete": 0, "partial": 0, "not started": 0}
    for school_id in school_ids:
        progress = archive_progress(output_dir, school_id, page_names, selected_years)
        if progress is None:
            label = "not started"
            print(f"{label}: {school_id}")
        else:
            completed, expected = progress
            label = "complete" if expected > 0 and completed == expected else "partial"
            print(f"{label}: {school_id} ({completed}/{expected})")
        summary[label] += 1
    print(
        "summary: "
        f"{summary['complete']} complete, "
        f"{summary['partial']} partial, "
        f"{summary['not started']} not started"
    )


def _pending_school_ids(
    output_dir: Path,
    school_ids: Sequence[int],
    page_names: Sequence[str],
    selected_years: Optional[Sequence[int]],
    overwrite: bool,
    refresh_catalogue: bool,
) -> List[int]:
    pending = []
    for school_id in school_ids:
        progress = archive_progress(output_dir, school_id, page_names, selected_years)
        if not overwrite and not refresh_catalogue and progress is not None:
            completed, expected = progress
            if expected > 0 and completed == expected:
                print(
                    f"complete: {school_id} already downloaded ({completed}/{expected})",
                    flush=True,
                )
                continue
        pending.append(school_id)
    return pending


def _validate_runtime_args(args: argparse.Namespace) -> None:
    if (
        args.delay < 0
        or args.max_retries < 0
        or args.timeout <= 0
        or args.captcha_attempts < 1
        or args.captcha_delay < 0
    ):
        raise ValueError("Delays/retries cannot be negative and timeout must be positive")


async def _download_pending_schools(
    args: argparse.Namespace,
    page: Page,
    school_ids: Sequence[int],
    page_names: Sequence[str],
    captcha_solver: Optional[ClickSolver],
) -> Dict[int, str]:
    failures = {}
    for school_id in school_ids:
        try:
            await download_school(
                page=page,
                school_id=school_id,
                output_dir=args.output,
                page_names=page_names,
                timeout_ms=int(args.timeout * 1000),
                max_retries=args.max_retries,
                delay_seconds=args.delay,
                overwrite=args.overwrite,
                selected_years=args.years,
                refresh_catalogue=args.refresh_catalogue,
                captcha_solver=captcha_solver,
            )
        except (AcquisitionError, SnapshotValidationError) as error:
            if not isinstance(error, ChallengeError) or not error.recorded:
                append_failure(
                    args.output,
                    {
                        "school_id": school_id,
                        "error_type": type(error).__name__,
                        "error": str(error),
                    },
                )
            await _save_failure_artifacts(page, args.output, school_id)
            if isinstance(error, ChallengeError):
                print(f"deferred {school_id} after Cloudflare challenge: {error}")
            else:
                print(f"deferred {school_id} after discovery failure: {error}")
            failures[school_id] = str(error)
    return failures


def _find_incomplete_schools(
    output_dir: Path,
    school_ids: Sequence[int],
    page_names: Sequence[str],
    selected_years: Optional[Sequence[int]],
    failures: Mapping[int, str],
) -> Dict[int, str]:
    incomplete = dict(failures)
    for school_id in school_ids:
        progress = archive_progress(output_dir, school_id, page_names, selected_years)
        if progress is None:
            incomplete.setdefault(school_id, "year catalogue is unavailable")
            continue
        completed, expected = progress
        if expected == 0 or completed != expected:
            incomplete.setdefault(school_id, f"incomplete snapshots: {completed}/{expected}")
    return incomplete


async def run(args: argparse.Namespace) -> None:
    """Run a configured acquisition session."""
    school_ids = list(args.school_ids)
    if args.school_ids_file:
        school_ids.extend(_read_school_ids(args.school_ids_file))
    school_ids = list(dict.fromkeys(school_ids))
    if not school_ids:
        raise ValueError("Provide at least one school ID or --school-ids-file")
    _validate_runtime_args(args)

    page_names = args.page_types or list(PAGE_TYPES)
    if args.status:
        _report_status(args.output, school_ids, page_names, args.years)
        return

    pending_school_ids = _pending_school_ids(
        args.output,
        school_ids,
        page_names,
        args.years,
        args.overwrite,
        args.refresh_catalogue,
    )

    if not pending_school_ids:
        update_retry_queue(args.output, school_ids, {})
        return

    args.output.mkdir(parents=True, exist_ok=True)
    args.profile_dir.mkdir(parents=True, exist_ok=True)

    browser_factory = async_patchright if args.browser_backend == "patchright" else async_playwright
    async with browser_factory() as playwright:
        if args.browser_backend == "patchright":
            context: BrowserContext = await playwright.chromium.launch_persistent_context(
                user_data_dir=args.profile_dir,
                channel="chrome",
                headless=args.headless,
                no_viewport=True,
            )
            solver_framework = FrameworkType.PATCHRIGHT
        else:
            context = await playwright.chromium.launch_persistent_context(
                user_data_dir=args.profile_dir,
                headless=args.headless,
            )
            solver_framework = FrameworkType.PLAYWRIGHT
        context.set_default_timeout(args.timeout * 1000)
        page = context.pages[0] if context.pages else await context.new_page()
        cdp_session = await context.new_cdp_session(page)
        await cdp_session.send("Network.enable")
        await cdp_session.send("Network.setCacheDisabled", {"cacheDisabled": True})
        captcha_solver = None
        if args.solve_captchas:
            logging.getLogger("playwright_captcha").setLevel(logging.CRITICAL)
            captcha_solver = ClickSolver(
                framework=solver_framework,
                page=page,
                max_attempts=args.captcha_attempts,
                attempt_delay=args.captcha_delay,
            )
        try:
            if captcha_solver is not None:
                await captcha_solver.prepare()
            failures = await _download_pending_schools(
                args, page, pending_school_ids, page_names, captcha_solver
            )
        finally:
            if captcha_solver is not None:
                await captcha_solver.cleanup()
            await cdp_session.detach()
            await context.close()

    incomplete = _find_incomplete_schools(
        args.output,
        school_ids,
        page_names,
        args.years,
        failures,
    )
    retry_queue = update_retry_queue(args.output, school_ids, incomplete)
    if incomplete:
        raise IncompleteRunError(
            f"{len(incomplete)} school(s) incomplete; retry queue written to {retry_queue}"
        )


def cli(argv: Optional[Sequence[str]] = None) -> None:
    """Parse arguments and run the downloader."""
    args = build_parser().parse_args(argv)
    try:
        asyncio.run(run(args))
    except (IncompleteRunError, ValueError, OSError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    cli()
