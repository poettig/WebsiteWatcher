#!/usr/bin/env python3

import argparse
import datetime
import difflib
import hashlib
import importlib.util
import json
import logging
import os
import re
import time
from enum import Enum
from pathlib import Path

import bs4
import selenium.webdriver.remote.webdriver
import urllib3
from selenium import webdriver
from selenium.common.exceptions import JavascriptException, NoSuchElementException, TimeoutException, WebDriverException
from selenium.webdriver.firefox import service
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.support.ui import WebDriverWait

spec = importlib.util.spec_from_file_location("notifier.py", "/usr/local/bin/notifier.py")
if spec is None or spec.loader is None:
    raise ImportError("Cannot load '/usr/local/bin/notifier.py'.")
notifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notifier)

CONFIG_REQUIRED_PAGE_KEYS = ["name", "url"]
CONFIG_OPTIONAL_PAGE_KEYS = ["css_selector", "recipient", "page_load_wait_time", "remove_css_selectors"]
# Must be lower than the 120s after which selenium gives up waiting for the driver
PAGE_LOAD_TIMEOUT = 60
# How long the watched content has to stay unchanged to count as loaded
CONTENT_QUIET_TIME = 2

print_progress: bool = True
driver: selenium.webdriver.remote.webdriver.WebDriver | None = None


class DiffResult(Enum):
    NO_CHANGE = 1
    INITIALIZED = 2
    CHANGE = 3
    SELECTOR_CHANGED = 4


class NoContentError(Exception):
    pass


def send_notification(recipient: str, message: str) -> None:
    if not recipient:
        return

    notifier.send_notification("Website Watcher", message, recipient)


def wait_for_content(
    web_driver: selenium.webdriver.remote.webdriver.WebDriver,
    css_selector: str,
    max_wait: int,
) -> None:
    last_content = None
    stable_since = time.monotonic()

    def is_stable(d: selenium.webdriver.remote.webdriver.WebDriver) -> bool:
        nonlocal last_content, stable_since
        content = d.execute_script(
            "return Array.from(document.querySelectorAll(arguments[0]), e => e.outerHTML).join('')", css_selector
        )
        if content != last_content:
            last_content = content
            stable_since = time.monotonic()
        return bool(content) and time.monotonic() - stable_since >= CONTENT_QUIET_TIME

    start = time.monotonic()
    try:
        WebDriverWait(web_driver, max_wait, poll_frequency=0.1).until(is_stable)
    except TimeoutException:
        logging.warning(f"  Content did not settle within {max_wait}s, using it as it is.")
    except JavascriptException:
        # The browser does not know all selectors BeautifulSoup supports, e.g. ':-soup-contains()'
        logging.warning(f"  Cannot watch '{css_selector}' in the browser, waiting {max_wait}s instead.")
        time.sleep(max(0.0, max_wait - (time.monotonic() - start)))


def get_driver(geckodriver_path: str) -> selenium.webdriver.remote.webdriver.WebDriver:
    global driver

    if driver is not None:
        return driver

    logging.info("  Initializing selenium driver...")
    options = Options()
    options.add_argument("-headless")
    firefox_service = service.Service(executable_path=geckodriver_path, log_path=os.devnull)
    new_driver = webdriver.Firefox(service=firefox_service, options=options)

    # Remember the driver right away, so it gets closed even if configuring it fails
    driver = new_driver
    new_driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
    return new_driver


def get_rendered_dom(url: str, css_selector: str, max_wait: int, geckodriver_path: str) -> str:
    web_driver = get_driver(geckodriver_path)

    logging.info("  Fetching page...")
    web_driver.get(url)

    # The page is loaded at this point, but JavaScript might still be adding content
    logging.info(f"  Waiting up to {max_wait}s for content to settle...")
    wait_for_content(web_driver, css_selector, max_wait)

    # Get full DOM and remove all carriage returns as this will cause problems with caching
    return web_driver.execute_script("return document.documentElement.outerHTML").replace("\r", "")


def get_file_name_for_url(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def get_file_path_for_url(url: str, base_dir: str) -> Path:
    return Path(base_dir) / get_file_name_for_url(url)


def read_cache(url: str, cache_dir: str) -> tuple[str, list[str]]:
    filepath = get_file_path_for_url(url, cache_dir)

    if not filepath.is_file():
        return "", []

    with filepath.open() as fh:
        lines = fh.readlines()
        return lines[0].replace("\n", ""), [line.replace("\n", "") for line in lines[1:]]


def write_cache(url: str, css_selector: str, content: list[str], cache_dir: str) -> None:
    filepath = get_file_path_for_url(url, cache_dir)

    with filepath.open("w") as fh:
        fh.write(css_selector + "\n")
        for line in content:
            fh.write(line)
            if not line.endswith("\n"):
                fh.write("\n")


def get_failure_file_path(url: str, cache_dir: str) -> Path:
    return Path(cache_dir) / f"{get_file_name_for_url(url)}_failures"


def count_failure(url: str, cache_dir: str) -> int:
    filepath = get_failure_file_path(url, cache_dir)
    failures = 0

    if filepath.is_file():
        with filepath.open() as fh:
            try:
                failures = int(fh.read())
            except ValueError:
                logging.warning(f"Ignoring invalid failure count in '{filepath}'.")

    failures += 1

    with filepath.open("w") as fh:
        fh.write(str(failures))

    return failures


def reset_failures(url: str, cache_dir: str) -> int:
    filepath = get_failure_file_path(url, cache_dir)
    failures = 0

    if filepath.is_file():
        with filepath.open() as fh:
            try:
                failures = int(fh.read())
            except ValueError:
                logging.warning(f"Ignoring invalid failure count in '{filepath}'.")

        filepath.unlink()

    return failures


def extract_content(rendered_dom: str, css_selector: str, remove_css_selectors: list[str]) -> list[str]:
    # Load it into the BeautifulSoup parser
    dom_parser = bs4.BeautifulSoup(rendered_dom, "html.parser")

    # Extract the relevant parts by css selector
    relevant_parts = dom_parser.select(css_selector)

    logging.info("  Constructing content to compare...")

    content_to_compare = []
    part: bs4.Tag
    for idx, part in enumerate(relevant_parts):
        # The part might have been decomposed because of the remove selectors, skip if that happened
        if part.decomposed:
            continue

        # Remove everything that matches a filter_css_selector
        for selector in remove_css_selectors:
            # Use parent as the selector as the selector might match the current parts tag itself
            part_to_search_in = part.parent or part

            for to_decompose in part_to_search_in.select(selector):
                to_decompose.decompose()

        # Prettify it for comparison, filter out empty lines
        content_to_compare.extend(filter(lambda x: x, part.prettify().split("\n")))

        # Add separator if not the last element
        if idx != len(relevant_parts) - 1:
            content_to_compare.append("##### SEGEMENT SEPARATOR #####")

    return content_to_compare


def check_if_url_changed(
    page: dict, wait_time: int, cache_dir: str, diff_dir: str, geckodriver_path: str, recipient: str, max_failures: int
) -> tuple[DiffResult, str]:

    nickname = page["name"]
    url = page["url"]
    css_selector = page.get("css_selector", "html")
    remove_css_selectors = page.get("remove_css_selectors", [])

    logging.info(f"Checking '{nickname}' for changes...")
    logging.info("  Loading DOM...")

    # Get full rendered DOM
    rendered_dom = get_rendered_dom(url, css_selector, wait_time, geckodriver_path)

    content_to_compare = extract_content(rendered_dom, css_selector, remove_css_selectors)

    # Most likely the page did not load properly, keep the cache as it is
    if not content_to_compare:
        raise NoContentError(f"Nothing on the page matches the CSS selector `{css_selector}`.")

    # Only report the page as back if it was reported as failing before
    failures = reset_failures(url, cache_dir)
    if failures >= max_failures:
        message = f"URL can be checked again: [{nickname}]({url}), after {failures} failed attempts."
        logging.info(message)
        send_notification(recipient, message)

    logging.info("  Reading cache...")

    # Read the cached data
    cached_css_selector, cached_segment = read_cache(url, cache_dir)

    # Nothing to compare against, report that a new URL was initialized
    if not cached_segment:
        write_cache(url, css_selector, content_to_compare, cache_dir)
        logging.info("New page initialized.")
        return DiffResult.INITIALIZED, get_file_name_for_url(url)

    # If the css_selector changed, we need to re-init everything
    if css_selector != cached_css_selector:
        get_file_path_for_url(url, cache_dir).unlink()
        return DiffResult.SELECTOR_CHANGED, ""

    # Write the new segment to the cache
    write_cache(url, css_selector, content_to_compare, cache_dir)

    # Diff it
    logging.info("  Diffing...")
    diff_file_path = Path(diff_dir) / f"{get_file_name_for_url(url)}_diff_{int(time.time() * 1000)}.html"
    if cached_segment != content_to_compare:
        # Create the diff result
        with diff_file_path.open("w") as diff_file_handle:
            html = difflib.HtmlDiff(tabsize=4, wrapcolumn=80).make_file(cached_segment, content_to_compare)
            soup = bs4.BeautifulSoup(html, "html.parser")
            header = soup.new_tag("h3")
            header.string = f"[{nickname}] Change detected at {datetime.datetime.now()}"
            if soup.body is not None:
                soup.body.insert(0, header)
            diff_file_handle.write(soup.prettify())

        # Return the diff file name
        logging.info("Page changed.")
        return DiffResult.CHANGE, diff_file_path.name

    logging.info("No change detected.")
    return DiffResult.NO_CHANGE, ""


def clear_old_files(base_dir: str, max_age_in_seconds: int) -> None:
    for path in Path(base_dir).iterdir():
        if path.is_file() and time.time() - path.stat().st_mtime > max_age_in_seconds:
            path.unlink()


def check_key_exists(data: dict, config_key: str, page_idx: int = -1) -> None:
    if config_key not in data:
        message = f"Missing key `{config_key}`"

        if page_idx >= 0:
            message += f" in page {page_idx} ({data.get('name')})."
        else:
            message += " at the top level."

        raise ValueError(message)


def check_unknown_keys(data: dict, allowed_keys: list, page_idx: int = -1) -> None:
    diff = [item for item in data if item not in allowed_keys]
    if len(diff) != 0:
        message = f"Extraneous keys {diff}"

        if page_idx >= 0:
            message += f" in page {page_idx + 1}."
        else:
            message += " at the top level."

        logging.warning(message)


def parse_pages_config(pages_config_path: str) -> list[dict]:
    if not Path(pages_config_path).is_file():
        raise ValueError(f"Then config file '{pages_config_path}' does not exist.")

    with Path(pages_config_path).open() as fh:
        # Parse JSON and check for consistency
        try:
            pages_conf = json.load(fh)
        except json.JSONDecodeError as jde:
            raise ValueError(f"Failed to read config: {jde}") from jde

        if not isinstance(pages_conf, list):
            raise ValueError("The list of pages is not a list.")

        for idx, page in enumerate(pages_conf):
            # Check if all required page keys exist
            for key in CONFIG_REQUIRED_PAGE_KEYS:
                check_key_exists(page, key, idx)

            # Check if there are unknown page keys
            check_unknown_keys(page, CONFIG_REQUIRED_PAGE_KEYS + CONFIG_OPTIONAL_PAGE_KEYS, idx)

        return pages_conf


def handle_failure(page: dict, cache_dir: str, recipient: str, max_failures: int, error: Exception) -> None:
    nickname = page["name"]
    url = page["url"]
    failures = count_failure(url, cache_dir)
    error_message = f"Could not check [{nickname}]({url}), {failures} time(s) in a row: {error}"

    # Keep the cache from expiring while the page is failing
    cache_file_path = get_file_path_for_url(url, cache_dir)
    if cache_file_path.is_file():
        os.utime(cache_file_path)

    if failures >= max_failures:
        logging.error(error_message)
    else:
        logging.warning(error_message)

    # Notify only once per outage
    if failures == max_failures:
        reason = str(error) if isinstance(error, NoContentError) else "The page could not be loaded."
        message = f"URL could not be checked: [{nickname}]({url}), {failures} times in a row.\n{reason}"
        send_notification(recipient, message)


def report_result(
    page: dict, result: DiffResult, file_name: str, recipient: str, cache_url: str | None, diff_url: str | None
) -> None:
    nickname = page["name"]
    url = page["url"]

    if result == DiffResult.INITIALIZED:
        message = f"Initialized new URL to watch: [{nickname}]({url})."
        message += f"\nUsed CSS selector: `{page.get('css_selector', 'html')}`."

        if cache_url is not None:
            message += "\nThe segment that will be scanned for can be checked"
            message += f" for correctness [here]({cache_url}{file_name})."
            message += "\nFirst line is the CSS selector and not part of the segment."

        send_notification(recipient, message)
    elif result == DiffResult.CHANGE:
        message = f"URL changed: [{nickname}]({url})."

        if diff_url is not None:
            message += f"\nThe diff result can be found [here]({diff_url}{file_name})."

        send_notification(recipient, message)


def check_change(
    pages: list[dict],
    cache_dir: str,
    cache_url: str | None,
    diff_dir: str,
    diff_url: str | None,
    geckodriver_path: str,
    default_recipient: str | None = None,
    default_page_load_wait_time: int = 15,
    max_failures: int = 3,
) -> None:

    for page in pages:
        nickname = page["name"]
        url = page["url"]
        recipient = page.get("recipient", default_recipient)
        wait_time = page.get("page_load_wait_time", default_page_load_wait_time)

        # Maybe has to run twice if the selector changed
        for _ in range(2):
            try:
                result, file_name = check_if_url_changed(
                    page, wait_time, cache_dir, diff_dir, geckodriver_path, recipient, max_failures
                )
            except (ValueError, NoSuchElementException) as err:
                error_message = f"Error occured for [{nickname}]({url}): {err}"
                logging.error(error_message)
                send_notification(recipient, error_message)
                break
            # urllib3 errors occur if the driver itself does not respond in time
            except (WebDriverException, urllib3.exceptions.HTTPError, NoContentError) as e:
                handle_failure(page, cache_dir, recipient, max_failures, e)

                # The driver might be in a broken state, start with a fresh one for the next page
                close_driver()
                break

            # Repeat the check for initalization
            if result == DiffResult.SELECTOR_CHANGED:
                continue

            report_result(page, result, file_name, recipient, cache_url, diff_url)
            break


def close_driver() -> None:
    global driver

    if driver is not None:
        try:
            driver.quit()
            logging.info("Closed selenium driver.")
        except (WebDriverException, urllib3.exceptions.HTTPError) as e:
            logging.warning(f"Failed to close selenium driver: {e}")
        driver = None


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("pages", help="A JSON file with website configs to be monitored.")
    parser.add_argument("geckodriver_path", help="The path to the geckodriver to use.")
    parser.add_argument("--cache-dir", "-cd", required=True, help="The directory to store comparison cache files in.")
    parser.add_argument(
        "--cache-url",
        "-cu",
        help=(
            "The URL were the cache results are accessible (if you want that)."
            " For this to work, --cache-dir needs to be served by a webserver."
        ),
    )
    parser.add_argument("--diff-dir", "-dd", required=True, help="The directory to store diff results in.")
    parser.add_argument(
        "--diff-url",
        "-du",
        help=(
            "The URL were the diff results are accessible (if you want that)."
            " For this to work, --diff-dir needs to be served by a webserver."
        ),
    )
    parser.add_argument(
        "--default-recipient",
        "-r",
        default=None,
        help=(
            "The default notification recipient that gets errors regarding the URL file. "
            "Defaults to None (no notifications sent)."
        ),
    )
    parser.add_argument(
        "--default-page-load-wait-time",
        "-t",
        type=int,
        default=15,
        help=(
            "The default maximum time to wait for the content of a page to settle if not given in a page configuration."
            " Defaults to 15 seconds."
        ),
    )
    parser.add_argument(
        "--max-failures",
        type=int,
        default=3,
        help="Send a notification if a website could not be checked in this many consecutive runs. Defaults to 3.",
    )
    parser.add_argument("--quiet", "-q", action="store_true", help="Supress output (except errors and stack traces).")
    parser.add_argument(
        "--max-age",
        type=int,
        default=7 * 24 * 60 * 60,
        help="The maximum age for a file (diff or cache) to be kept around without modification. Defaults to 7 days.",
    )
    args = parser.parse_args()

    if args.max_failures < 1:
        parser.error("--max-failures must be at least 1.")

    level = logging.ERROR if args.quiet else logging.INFO
    logging.basicConfig(level=level, format="[%(asctime)s] %(levelname)8s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    if args.diff_url is not None:
        if not re.match(r"https?://", args.diff_url):
            raise ValueError("--diff-url is not valid (protocol missing or invalid).")

        # Add endpoint path terminator if it is missing
        if not args.diff_url.endswith("/"):
            args.diff_url += "/"

    # Create directories if they do not exist
    for directory in [args.cache_dir, args.diff_dir]:
        if not Path(directory).is_dir():
            Path(directory).mkdir(parents=True)

    try:
        pages_config = parse_pages_config(args.pages)
    except ValueError as config_error:
        msg = f"Error in config file: {config_error}"
        send_notification(args.default_recipient, msg)
        logging.error(msg)
        close_driver()
        exit(1)

    run_start = time.time()
    check_change(
        pages_config,
        args.cache_dir,
        args.cache_url,
        args.diff_dir,
        args.diff_url,
        args.geckodriver_path,
        args.default_recipient,
        args.default_page_load_wait_time,
        args.max_failures,
    )
    clear_old_files(args.cache_dir, args.max_age)
    clear_old_files(args.diff_dir, args.max_age)

    close_driver()
