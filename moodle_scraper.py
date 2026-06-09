from __future__ import annotations

import argparse
import asyncio
import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qs, unquote, urlparse

from playwright.async_api import (
    BrowserContext,
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)


DOWNLOAD_EXTENSIONS = {
    ".pdf",
    ".doc",
    ".docx",
    ".ppt",
    ".pptx",
    ".xls",
    ".xlsx",
    ".zip",
    ".rar",
    ".7z",
    ".txt",
    ".csv",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".mp4",
    ".mp3",
}

# Moodle themes differ between schools, so the scraper tries several common
# section containers and title selectors instead of relying on one HTML shape.
SECTION_SELECTORS = [
    "li.section",
    "li.course-section",
    "section.course-section",
    "div.course-section",
]

SECTION_TITLE_SELECTORS = [
    ".sectionname",
    ".section-title",
    "h3",
    "h4",
    "[data-for='section_title']",
]

COURSE_TITLE_SELECTORS = [
    "h1",
    ".page-header-headings h1",
    "header h1",
    ".course-content h2",
]


@dataclass(frozen=True)
class CourseSection:
    """A Moodle section name plus its index in the matched section locator."""

    name: str
    selector_index: int


@dataclass(frozen=True)
class ResourceLink:
    """A candidate downloadable resource discovered on the course page."""

    url: str
    label: str


def sanitize_name(value: str, fallback: str) -> str:
    """Return a filesystem-safe name while preserving readable Moodle labels."""

    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip()
    value = re.sub(r"\s+", " ", value)
    value = value.rstrip(". ")
    return value[:120] or fallback


def unique_path(path: Path) -> Path:
    """Avoid overwriting existing downloads by adding a numeric suffix."""

    if not path.exists():
        return path

    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    counter = 2
    while True:
        candidate = parent / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def parse_content_disposition(header_value: str) -> str | None:
    """Extract filename from Content-Disposition header."""
    if not header_value:
        return None
    match = re.search(r'filename\*?\s*=\s*(?:utf-8\'\')?["\']?([^"\';\n]+)["\']?', header_value, re.IGNORECASE)
    if match:
        return unquote(match.group(1))
    match_fallback = re.search(r'filename\s*=\s*["\']?([^"\';\n]+)["\']?', header_value, re.IGNORECASE)
    if match_fallback:
        return unquote(match_fallback.group(1))
    return None


def infer_filename(url: str, label: str, fallback: str = "material") -> str:
    """Infer the best local filename from URL metadata, path, or link text."""

    parsed = urlparse(url)
    query = parse_qs(parsed.query)

    for key in ("filename", "file", "name"):
        if query.get(key):
            return sanitize_name(unquote(query[key][0]), fallback)

    path_name = Path(unquote(parsed.path)).name
    if path_name and "." in path_name and path_name.lower() not in ("view.php", "index.php"):
        return sanitize_name(path_name, fallback)

    clean_label = sanitize_name(label, fallback)
    if Path(clean_label).suffix:
        return clean_label
    return f"{clean_label}.html"


def looks_like_file_url(url: str, label: str) -> bool:
    """Decide whether a Moodle link probably points to downloadable content."""

    parsed = urlparse(url)
    suffix = Path(unquote(parsed.path)).suffix.lower()
    if suffix in DOWNLOAD_EXTENSIONS:
        return True

    moodle_patterns = (
        "/mod/resource/view.php",
        "/pluginfile.php/",
        "/webservice/pluginfile.php/",
        "/mod/folder/view.php",
    )
    if any(pattern in url for pattern in moodle_patterns):
        return True

    label_suffix = Path(label.strip()).suffix.lower()
    return label_suffix in DOWNLOAD_EXTENSIONS


def configure_logging(log_file: Path) -> None:
    """Log both to the terminal and to a file so skipped resources are auditable."""

    log_file.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )


async def first_visible_text(page: Page, selectors: Iterable[str], fallback: str) -> str:
    """Return the first visible non-empty text from a list of selector guesses."""

    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if await locator.count() and await locator.is_visible():
                text = (await locator.inner_text()).strip()
                if text:
                    return text
        except PlaywrightError:
            continue
    return fallback


async def ensure_logged_in(context: BrowserContext, page: Page, login_url: str, state_path: Path) -> None:
    """Let the user complete CAS login once, then persist browser session state."""

    logging.info("Opening login page: %s", login_url)
    await page.goto(login_url, wait_until="domcontentloaded")

    print()
    print("Log in manually in the opened browser window.")
    print("When Moodle is visible after CAS login, return here and press Enter.")
    await asyncio.to_thread(input)

    await context.storage_state(path=str(state_path))
    logging.info("Session saved to %s", state_path)


async def discover_sections(page: Page) -> list[CourseSection]:
    """Find Moodle course sections using theme-tolerant selector fallbacks."""

    for selector in SECTION_SELECTORS:
        sections = page.locator(selector)
        count = await sections.count()
        if count:
            found: list[CourseSection] = []
            for index in range(count):
                section = sections.nth(index)
                name = ""
                for title_selector in SECTION_TITLE_SELECTORS:
                    title = section.locator(title_selector).first
                    if await title.count():
                        name = (await title.inner_text()).strip()
                        if name:
                            break
                if not name:
                    name = f"Sekcja {index + 1}"
                
                # Ignore fake sections (collapse/expand all toggles)
                lower_name = name.lower()
                ignore_keywords = ("zwiń wszystko", "rozwiń wszystko", "collapse all", "expand all", "zminimalizuj", "zmniejsz wszystko")
                if any(kw in lower_name for kw in ignore_keywords):
                    continue

                found.append(CourseSection(sanitize_name(name, f"Sekcja {index + 1}"), index))
            logging.info("Found %d course sections with selector %s", len(found), selector)
            return found

    logging.warning("No Moodle sections detected; treating whole page as one section")
    return [CourseSection("Materialy", 0)]


async def collect_links_from_section(page: Page, section: CourseSection) -> list[ResourceLink]:
    """Collect unique downloadable links from one detected Moodle section."""

    if section.name == "Materialy":
        # If no section containers were found, scan the whole page as one bucket.
        root = page
    else:
        section_selector = ", ".join(SECTION_SELECTORS)
        root = page.locator(section_selector).nth(section.selector_index)

    links = root.locator("a[href]")
    count = await links.count()
    resources: list[ResourceLink] = []

    for index in range(count):
        link = links.nth(index)
        href = await link.get_attribute("href")
        if not href:
            continue
        label = (await link.inner_text()).strip() or href
        if looks_like_file_url(href, label):
            resources.append(ResourceLink(url=href, label=label))

    # Keep the first label for a URL and drop duplicates that Moodle often repeats.
    unique: dict[str, ResourceLink] = {}
    for resource in resources:
        unique.setdefault(resource.url, resource)
    return list(unique.values())


async def download_resource(context: BrowserContext, page: Page, resource: ResourceLink, target_dir: Path) -> Path | None:
    """Download a resource through the browser, falling back to an HTTP request."""

    target_dir.mkdir(parents=True, exist_ok=True)
    filename = infer_filename(resource.url, resource.label)
    target = unique_path(target_dir / filename)

    try:
        download = None
        try:
            # We expect a download with a short timeout. If it is a direct download,
            # it will start almost immediately after page.goto starts.
            async with page.expect_download(timeout=5000) as download_info:
                try:
                    await page.goto(resource.url, wait_until="domcontentloaded")
                except PlaywrightError as exc:
                    if "Download is starting" in str(exc):
                        # Suppress this error inside the block so the context manager doesn't cancel the waiter
                        pass
                    else:
                        raise
            download = await download_info.value
        except PlaywrightTimeoutError:
            # No download started, meaning it is probably a normal HTML wrapper page.
            pass

        if download:
            suggested = sanitize_name(download.suggested_filename, target.name)
            target = unique_path(target_dir / suggested)
            await download.save_as(str(target))
            logging.info("Downloaded %s", target)
            return target

        # Check if it is a Moodle Folder activity
        folder_form = page.locator('form[action*="download_folder.php"]').first
        if await folder_form.count():
            action = await folder_form.get_attribute("action")
            from urllib.parse import urljoin
            download_url = urljoin(page.url, action)
            
            id_input = folder_form.locator('input[name="id"]').first
            if await id_input.count():
                folder_id = await id_input.get_attribute("value")
                if folder_id:
                    if "?" in download_url:
                        download_url = f"{download_url}&id={folder_id}"
                    else:
                        download_url = f"{download_url}?id={folder_id}"
            
            logging.info("Found Moodle folder download: %s", download_url)
            response = await context.request.get(download_url, timeout=120000)
            if response.ok:
                body = await response.body()
                
                folder_name = sanitize_name(resource.label, "folder")
                # Remove common Moodle label suffixes
                for suffix in (" _folder", "_folder", " folder", "-folder"):
                    if folder_name.lower().endswith(suffix):
                        folder_name = folder_name[:-len(suffix)].strip()
                        break
                
                folder_dir = unique_path(target_dir / folder_name)
                folder_dir.mkdir(parents=True, exist_ok=True)
                
                import io
                import zipfile
                try:
                    with zipfile.ZipFile(io.BytesIO(body)) as z:
                        z.extractall(str(folder_dir))
                    logging.info("Extracted Moodle folder to %s", folder_dir)
                    return folder_dir
                except zipfile.BadZipFile:
                    zip_target = unique_path(target_dir / f"{folder_name}.zip")
                    zip_target.write_bytes(body)
                    logging.warning("Failed to unzip folder, saved as ZIP archive: %s", zip_target)
                    return zip_target
            else:
                logging.warning("Failed to download Moodle folder (%s): %s", response.status, download_url)
                return None

        # If it was a webpage, inspect it for embedded resources (e.g. PDF view in iframe/object)
        embedded_url = None
        iframe = page.locator("iframe#resourceobject").first
        if await iframe.count():
            embedded_url = await iframe.get_attribute("src")

        if not embedded_url:
            obj = page.locator("object#resourceobject").first
            if await obj.count():
                embedded_url = await obj.get_attribute("data")

        if not embedded_url:
            workaround = page.locator(".resourceworkaround a").first
            if await workaround.count():
                embedded_url = await workaround.get_attribute("href")

        if not embedded_url:
            content_iframe = page.locator(".resourcecontent iframe").first
            if await content_iframe.count():
                embedded_url = await content_iframe.get_attribute("src")

        if embedded_url:
            logging.info("Found embedded resource in wrapper: %s", embedded_url)
            filename = infer_filename(embedded_url, resource.label)
            target = unique_path(target_dir / filename)
            
            response = await context.request.get(embedded_url, timeout=120000)
            if response.ok:
                cd = response.headers.get("content-disposition")
                remote_name = parse_content_disposition(cd) if cd else None
                if remote_name:
                    filename = sanitize_name(remote_name, filename)
                    target = unique_path(target_dir / filename)
                body = await response.body()
                target.write_bytes(body)
                logging.info("Saved %s", target)
                return target
            else:
                logging.warning("Failed to download embedded resource (%s): %s", response.status, embedded_url)
                return None

        # Fallback if no embedded resource was found: request the original URL via HTTP
        response = await context.request.get(resource.url, timeout=120000)
        if response.ok:
            cd = response.headers.get("content-disposition")
            remote_name = parse_content_disposition(cd) if cd else None
            if remote_name:
                filename = sanitize_name(remote_name, filename)
                target = unique_path(target_dir / filename)
            body = await response.body()
            target.write_bytes(body)
            logging.info("Saved %s", target)
            return target
        else:
            logging.warning("Skipping unavailable resource (%s): %s", response.status, resource.url)
            return None

    except PlaywrightError as exc:
        logging.exception("Failed to download %s: %s", resource.url, exc)
        return None


async def scrape_course(
    course_url: str,
    login_url: str,
    output_dir: Path,
    state_path: Path,
    headless: bool,
    reset_session: bool,
) -> Path:
    """Scrape one Moodle course into folders and return the created ZIP archive."""

    output_dir.mkdir(parents=True, exist_ok=True)
    configure_logging(output_dir / "moodle_scraper.log")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=headless)
        state = str(state_path) if state_path.exists() and not reset_session else None
        context = await browser.new_context(accept_downloads=True, storage_state=state)
        page = await context.new_page()

        if not state:
            await ensure_logged_in(context, page, login_url, state_path)

        logging.info("Opening course: %s", course_url)
        await page.goto(course_url, wait_until="load")

        course_name = await first_visible_text(page, COURSE_TITLE_SELECTORS, "Kurs Moodle")
        safe_course_name = sanitize_name(course_name, "Kurs Moodle")
        course_dir = output_dir / safe_course_name
        course_dir.mkdir(parents=True, exist_ok=True)

        sections = await discover_sections(page)
        for section in sections:
            section_dir = course_dir / sanitize_name(section.name, "Sekcja")
            section_dir.mkdir(parents=True, exist_ok=True)
            resources = await collect_links_from_section(page, section)
            logging.info("%s: %d downloadable resources", section.name, len(resources))

            for resource in resources:
                await download_resource(context, page, resource, section_dir)
                # Return to the course after each resource because navigation to
                # a file or Moodle activity can replace the current page content.
                await page.goto(course_url, wait_until="domcontentloaded")

        await browser.close()

    zip_base = output_dir / safe_course_name
    zip_path = Path(shutil.make_archive(str(zip_base), "zip", root_dir=output_dir, base_dir=safe_course_name))
    logging.info("Created archive %s", zip_path)
    return zip_path


def parse_args() -> argparse.Namespace:
    """Parse command-line options used by the scraper entry point."""

    parser = argparse.ArgumentParser(description="Download Moodle course materials with Playwright.")
    parser.add_argument("--course-url", help="Full Moodle course URL.")
    parser.add_argument("--login-url", help="CAS or Moodle login URL.")
    parser.add_argument("--output-dir", default="downloads", help="Directory for course folders and ZIP files.")
    parser.add_argument("--state", default="state.json", help="Path to saved Playwright session state.")
    parser.add_argument("--headless", action="store_true", help="Run browser without visible window after session exists.")
    parser.add_argument("--reset-session", action="store_true", help="Ignore existing state.json and log in again.")
    
    args = parser.parse_args()

    # Check if either parameter is missing, and guide the user interactively
    if not args.login_url or not args.course_url:
        print("======================================================")
        print("               MOODLE SCRAPER - KREATOR               ")
        print("======================================================")
        print("Wprowadź dane poniżej lub naciśnij [Enter] dla wartości domyślnej.")
        print()
        
        if not args.login_url:
            default_login = "https://e-uczelnia.uek.krakow.pl/login/index.php"
            val = input(f"-> Adres logowania Moodle [{default_login}]: ").strip()
            args.login_url = val if val else default_login
            
        if not args.course_url:
            while True:
                val = input("-> Adres kursu Moodle (np. https://e-uczelnia.uek.krakow.pl/course/view.php?id=35301): ").strip()
                if val:
                    args.course_url = val
                    break
                print("Błąd: Adres kursu Moodle jest wymagany!")
                
        if not args.reset_session:
            state_file = Path(args.state)
            if state_file.exists():
                val = input("-> Znaleziono zapisaną sesję. Czy chcesz zalogować się ponownie? (t/N): ").strip().lower()
                args.reset_session = val in ("t", "y", "yes", "tak")
            
        print()
        print("Uruchamianie scrapera... Proszę czekać.")
        print("======================================================")
        print()

    return args


def main() -> None:
    """CLI entry point: parse options, run the async scraper, print the archive."""

    args = parse_args()
    zip_path = asyncio.run(
        scrape_course(
            course_url=args.course_url,
            login_url=args.login_url,
            output_dir=Path(args.output_dir),
            state_path=Path(args.state),
            headless=args.headless,
            reset_session=args.reset_session,
        )
    )
    print(f"Archive created: {zip_path}")


if __name__ == "__main__":
    main()
