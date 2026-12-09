#!/usr/bin/env python3
"""Build the atlas search index by crawling the source directory listing.

Writes ``roms.json.gz`` and ``meta.json`` into the output directory (default:
``<repo>/data``). A run is all-or-nothing: if any directory cannot be read or
the result looks wrong, nothing is written and the exit code is non-zero, so a
bad run can never replace a good index.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import os
import posixpath
import re
import sys
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Protocol
from urllib.parse import parse_qs, quote, unquote, urlsplit

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger("atlas")

# Schema 3: the source reorganised (path-style links instead of ?dir=/?file=,
# Sony split into top-level "Sony - PlayStation*" folders, Famicom renamed to
# "Nintendo Entertainment System", Genesis to "Mega Drive - Genesis", ...) and
# the index now covers only the popular Nintendo/SEGA/Sony platforms below.
SCHEMA_VERSION = 3
BASE_URL = os.environ.get("ATLAS_BASE_URL", "https://lolroms.com").rstrip("/")

# The only platforms indexed: (source path prefix, company, console). Source
# names must match the site exactly; the crawl refuses to publish when one of
# them comes back empty, so a rename cannot silently drop a platform. Sub
# folders below a prefix (T-En, CDN, BIOS, ...) belong to that platform.
# Newest systems are Wii (2006), PSP/PS2/DS (2004) and GameCube (2001):
# nothing newer (no Wii U, 3DS, PS3, ...) and no obscure makers are indexed.
PLATFORMS = (
    ("Nintendo/Game & Watch", "Nintendo", "Game & Watch"),
    ("Nintendo/Nintendo Entertainment System", "Nintendo", "Nintendo Entertainment System"),
    ("Nintendo/Super Famicom", "Nintendo", "Super Famicom"),
    ("Nintendo/Virtual Boy", "Nintendo", "Virtual Boy"),
    ("Nintendo/Game Boy", "Nintendo", "Game Boy"),
    ("Nintendo/Game Boy Color", "Nintendo", "Game Boy Color"),
    ("Nintendo/Game Boy Advance", "Nintendo", "Game Boy Advance"),
    ("Nintendo/Nintendo 64", "Nintendo", "Nintendo 64"),
    ("Nintendo/GameCube", "Nintendo", "GameCube"),
    ("Nintendo/DS", "Nintendo", "DS"),
    ("Nintendo/Wii", "Nintendo", "Wii"),
    ("SEGA/SG-1000 - SC-3000", "SEGA", "SG-1000 - SC-3000"),
    ("SEGA/Master System - Mark III", "SEGA", "Master System - Mark III"),
    ("SEGA/Mega Drive - Genesis", "SEGA", "Mega Drive - Genesis"),
    ("SEGA/Game Gear", "SEGA", "Game Gear"),
    ("SEGA/Saturn", "SEGA", "Saturn"),
    ("SEGA/DreamCast", "SEGA", "DreamCast"),
    ("Sony - PlayStation", "SONY", "PlayStation"),
    ("Sony - PlayStation 2", "SONY", "PlayStation 2"),
    ("Sony - PlayStation Portable", "SONY", "PlayStation Portable"),
)

ROOTS = tuple(prefix for prefix, _company, _console in PLATFORMS)


def platform_for_path(path: str) -> tuple[str, str] | None:
    """(company, console) for a source path, by longest PLATFORMS prefix.

    Matching is on whole segments and the longest prefix wins, so
    "Sony - PlayStation 2/..." does not match "Sony - PlayStation" and
    "Nintendo/Game Boy Color/..." does not match "Nintendo/Game Boy".
    """
    best: tuple[str, str, str] | None = None
    for prefix, company, console in PLATFORMS:
        if path == prefix or path.startswith(prefix + "/"):
            if best is None or len(prefix) > len(best[0]):
                best = (prefix, company, console)
    return (best[1], best[2]) if best else None

# The source sits behind a bot filter that answers 403 to short user agents.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

DEFAULT_OUT = Path(__file__).resolve().parent.parent / "data"
MIN_TOTAL = 1000
MIN_RATIO = 0.7  # a new index must keep at least this share of the previous one

RETRY_STATUSES = (429, 500, 502, 503, 504, 520, 521, 522, 523, 524)
ICONS = "\U0001F4C4\U0001F4C1\ufe0f"
SIZE_RE = re.compile(r"\d[\d,]*(?:\.\d+)?\s*(?:[KMGT]i?B|B)", re.IGNORECASE)
ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
DMY_DATE_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
# A suffix like ".7z" or ".zip" (must contain a letter, so folders such as
# "NES2.0" or "v1.01" are not mistaken for files).
FILE_SUFFIX_RE = re.compile(r"\.(?=.*[A-Za-z])[A-Za-z0-9]{2,10}$")


class ListingError(Exception):
    """A directory could not be fetched or did not look like a listing."""


@dataclass(frozen=True)
class FileRow:
    path: str  # relative to the source root, e.g. "Nintendo/Wii/Wii Sports (USA).7z"
    title: str
    date: str
    size: str


@dataclass(frozen=True)
class Listing:
    folders: tuple[str, ...]  # full relative paths of sub directories
    files: tuple[FileRow, ...]


@dataclass
class CrawlResult:
    files: dict[str, FileRow] = field(default_factory=dict)
    directories: int = 0
    duplicates: int = 0
    errors: list[str] = field(default_factory=list)


class Fetcher(Protocol):
    def listing(self, path: str) -> Listing: ...


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------


def normalize_text(value: str) -> str:
    """Lowercase and strip accents so "Pokémon" is found by "pokemon"."""
    decomposed = unicodedata.normalize("NFD", value)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def normalize_date(text: str) -> str:
    """Return an ISO date, or an empty string when the text is not a date."""
    text = text.strip()
    if ISO_DATE_RE.fullmatch(text):
        return text
    match = DMY_DATE_RE.fullmatch(text)
    if match:
        day, month, year = match.groups()
        return f"{year}-{month}-{day}"
    return ""


def parse_file_meta(text: str) -> tuple[str, str]:
    """Split "2026-08-27 • 982.15 MB" into (date, size)."""
    date = size = ""
    for part in (piece.strip() for piece in text.split("\u2022")):
        if not part:
            continue
        iso = normalize_date(part)
        if iso:
            date = iso
        elif SIZE_RE.fullmatch(part):
            size = re.sub(r"\s+", " ", part)
    return date, size


def clean_path(value: str) -> str | None:
    """Validate a relative source path, returning None if it looks unsafe."""
    path = value.strip("/")
    if not path:
        return None
    if any(segment in ("", ".", "..") for segment in path.split("/")):
        return None
    return path


def parse_listing(markup: bytes | str) -> Listing:
    """Parse one directory page into sub directories and files."""
    if isinstance(markup, bytes):
        soup = BeautifulSoup(markup, "lxml", from_encoding="utf-8")
    else:
        soup = BeautifulSoup(markup, "lxml")

    container = soup.select_one("div.list")
    if container is None:
        # Unknown directories answer 200 with a "not found" page, so the
        # status code alone cannot be trusted.
        text = soup.get_text(" ", strip=True)
        if "not found" in text.lower():
            raise ListingError("directory not found")
        title = soup.title.get_text(strip=True) if soup.title else "no title"
        raise ListingError(f"not a directory listing, layout may have changed ({title})")

    folders: list[str] = []
    files: list[FileRow] = []
    for row in container.select("div.row"):
        link = row.find("a", href=True)
        if link is None:
            continue
        meta = row.select_one("span.file-meta")
        split = urlsplit(link["href"])
        query = parse_qs(split.query)

        # Legacy layout: links were ?dir=<path> / ?file=<path>. The current
        # site uses path-style links ("/Nintendo/Wii/Game (USA).7z") and
        # ignores ?dir= entirely, so both shapes are accepted here.
        if "dir" in query or "file" in query:
            is_file = "file" in query
            path = clean_path(unquote(query["file" if is_file else "dir"][0]))
        else:
            path = clean_path(unquote(split.path))
            # Folders have no file-meta span; files do. A file without meta
            # is still recognised by its suffix ("...zip.!qB" partials have
            # meta; ".7z"/".zip" files are caught either way).
            is_file = meta is not None or (
                path is not None and bool(FILE_SUFFIX_RE.search(posixpath.basename(path)))
            )
        if not path:
            continue
        # qBittorrent incomplete downloads ("<game>.zip.!qB") are listed by
        # the source alongside complete files, but they are partial files --
        # indexing them would hand users broken downloads.
        if is_file and path.lower().endswith(".!qb"):
            continue

        if is_file:
            title = link.get_text().strip().lstrip(ICONS).strip()
            if not title:
                title = posixpath.splitext(posixpath.basename(path))[0]
            date, size = parse_file_meta(meta.get_text(" ", strip=True)) if meta else ("", "")
            files.append(FileRow(path=path, title=title, date=date, size=size))
        else:
            folders.append(path)

    return Listing(folders=tuple(folders), files=tuple(files))


def build_entry(row: FileRow) -> dict[str, str]:
    """Turn a crawled file into an index record.

    ``id`` stays the source path (that is what download links are built
    from); company/console are the canonical platform, so e.g. files under
    "Sony - PlayStation 2/T-En/..." are SONY / PlayStation 2.
    """
    parts = row.path.split("/")
    mapped = platform_for_path(row.path)
    if mapped:
        company, console = mapped
    else:  # ad-hoc --root crawls outside PLATFORMS keep the old split
        company = parts[0]
        console = parts[1] if len(parts) > 2 else ""
    folder = "/" + "/".join(parts[:-1])
    return {
        "id": "/" + row.path,
        "title": row.title,
        "company": company,
        "console": console,
        "folder": folder,
        "size": row.size,
        "date": row.date,
        "searchText": normalize_text(f"{row.title} {company} {console} {folder}"),
    }


# --------------------------------------------------------------------------
# fetching
# --------------------------------------------------------------------------


class RateLimiter:
    """Spaces request starts at least ``interval`` seconds apart, across threads."""

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        if self._interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            delay = self._next - now
            self._next = max(now, self._next) + self._interval
        if delay > 0:
            time.sleep(delay)


class Client:
    """HTTP client with retries, backoff, and a shared request rate limit."""

    def __init__(
        self,
        base_url: str = BASE_URL,
        *,
        retries: int = 1,
        delay: float = 0.25,
        # Read timeout must outlast Cloudflare's ~125s gateway limit so a
        # slow origin page comes back as a retryable 524, not a timeout.
        timeout: tuple[float, float] = (10, 150),
        retry_pause: float = 5.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._retries = retries
        self._timeout = timeout
        self._retry_pause = retry_pause
        self._limiter = RateLimiter(delay)
        self._local = threading.local()

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            retry = Retry(
                total=self._retries,
                backoff_factor=2.0,
                status_forcelist=RETRY_STATUSES,
                allowed_methods=("GET",),
                respect_retry_after_header=True,
                raise_on_status=False,
            )
            session = requests.Session()
            session.headers["User-Agent"] = USER_AGENT
            session.mount("https://", HTTPAdapter(max_retries=retry))
            session.mount("http://", HTTPAdapter(max_retries=retry))
            self._local.session = session
        return session

    def listing(self, path: str) -> Listing:
        # Path-style URL (the site ignores ?dir= since its reorg). The origin
        # is slow on big directories and sometimes answers 524/522 while it
        # generates a page; once generated, the page is cache-warm and loads
        # in seconds. So retry a few times, spaced out -- hammering the
        # origin with rapid retries only makes the 5xxs worse. The adapter
        # adds at most `retries` extra attempts per try here.
        url = f"{self._base_url}/{quote(path, safe='/')}" if path else f"{self._base_url}/"
        error: Exception | None = None
        for attempt in range(3):
            self._limiter.wait()
            try:
                response = self._session().get(url, timeout=self._timeout)
                response.raise_for_status()
                return parse_listing(response.content)
            except requests.RequestException as exc:
                error = ListingError(f"request failed: {exc}")
            except ListingError as exc:
                error = exc
            if attempt < 2:
                time.sleep(self._retry_pause * (attempt + 1))
        assert error is not None
        raise error


# --------------------------------------------------------------------------
# crawling
# --------------------------------------------------------------------------


def _attempt(fetch: Callable[[str], Listing], path: str) -> Listing | Exception:
    try:
        return fetch(path)
    except Exception as exc:  # reported by the caller, never swallowed
        return exc


def crawl(fetch: Callable[[str], Listing], roots: Iterable[str], workers: int = 4) -> CrawlResult:
    """Walk the tree breadth first, collecting every file below ``roots``."""
    frontier = list(dict.fromkeys(roots))
    seen = set(frontier)
    result = CrawlResult()
    level = 0

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        while frontier:
            outcomes = list(pool.map(lambda path: _attempt(fetch, path), frontier))
            next_frontier: list[str] = []

            for path, outcome in zip(frontier, outcomes):
                result.directories += 1
                if isinstance(outcome, Exception):
                    result.errors.append(f"{path}: {outcome}")
                    continue

                for child in outcome.folders:
                    if posixpath.dirname(child) != path:
                        log.warning("ignoring folder outside %r: %r", path, child)
                    elif child not in seen:
                        seen.add(child)
                        next_frontier.append(child)

                for row in outcome.files:
                    if posixpath.dirname(row.path) != path:
                        log.warning("ignoring file outside %r: %r", path, row.path)
                    elif row.path in result.files:
                        result.duplicates += 1
                    else:
                        result.files[row.path] = row

            level += 1
            log.info(
                "depth %d: %d directories, %d files so far, %d errors",
                level,
                result.directories,
                len(result.files),
                len(result.errors),
            )
            frontier = next_frontier

    return result


# --------------------------------------------------------------------------
# validation and output
# --------------------------------------------------------------------------


def expected_platforms(roots: Iterable[str]) -> list[tuple[str, str]]:
    """Canonical (company, console) each root must produce files for.

    A PLATFORMS prefix maps to its canonical pair. Any other root with a
    "/" is taken as company/console split at the first segment; a bare
    top-level name means "any console of this company" (console == "").
    """
    expected: list[tuple[str, str]] = []
    for root in roots:
        mapped = platform_for_path(root)
        if mapped:
            expected.append(mapped)
        elif "/" in root:
            company, console = root.split("/", 1)
            expected.append((company, console))
        else:
            expected.append((root, ""))
    return expected


def validate(
    entries: list[dict[str, str]],
    roots: Iterable[str],
    previous_total: int | None,
    allow_shrink: bool,
) -> list[str]:
    """Return a list of reasons the new index should not be published."""
    problems: list[str] = []
    total = len(entries)
    if total < MIN_TOTAL:
        problems.append(f"only {total} files found, expected at least {MIN_TOTAL}")

    by_company = Counter(entry["company"] for entry in entries)
    by_platform = Counter((entry["company"], entry["console"]) for entry in entries)
    for company, console in expected_platforms(roots):
        if console:
            if by_platform.get((company, console), 0) == 0:
                problems.append(f"no files found under {company}/{console!r}")
        elif by_company.get(company, 0) == 0:
            problems.append(f"no files found under {company!r}")

    if previous_total and not allow_shrink and total < previous_total * MIN_RATIO:
        problems.append(
            f"index shrank from {previous_total} to {total} files "
            f"(below {MIN_RATIO:.0%}); rerun with --allow-shrink if this is expected"
        )
    return problems


def read_meta(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def atomic_write(path: Path, data: bytes) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, path)


def serialize(entries: list[dict[str, str]]) -> bytes:
    return json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def write_outputs(entries: list[dict[str, str]], out_dir: Path) -> bool:
    """Write the index and metadata. Returns False when nothing changed."""
    raw = serialize(entries)
    digest = hashlib.sha256(raw).hexdigest()
    gz_path = out_dir / "roms.json.gz"
    meta_path = out_dir / "meta.json"

    previous = read_meta(meta_path)
    unchanged = (
        previous is not None
        and previous.get("contentHash") == digest
        and previous.get("schema") == SCHEMA_VERSION
        and gz_path.exists()
        and gz_path.stat().st_size > 0
    )
    if unchanged:
        return False

    by_console = Counter(
        f"{e['company']} - {e['console']}" if e["console"] else e["company"] for e in entries
    )
    meta = {
        "schema": SCHEMA_VERSION,
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "baseUrl": BASE_URL,
        "totalFiles": len(entries),
        "contentHash": digest,
        "companies": sorted({e["company"] for e in entries}),
        "consoles": sorted({e["console"] for e in entries if e["console"]}),
        "byConsoleCounts": dict(sorted(by_console.items())),
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write(gz_path, gzip.compress(raw, compresslevel=9, mtime=0))
    atomic_write(meta_path, (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return True


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------


def run(
    client: Fetcher,
    roots: tuple[str, ...],
    out_dir: Path,
    *,
    workers: int = 4,
    allow_shrink: bool = False,
    dry_run: bool = False,
    check_previous: bool = True,
) -> int:
    try:
        available = set(client.listing("").folders)
    except ListingError as exc:
        log.error("cannot read the source root: %s", exc)
        return 1
    top_levels = {root.split("/", 1)[0] for root in roots}
    unindexed = sorted(available - top_levels)
    if unindexed:
        log.info("source has %d top level directories that are not indexed", len(unindexed))

    started = time.monotonic()
    result = crawl(client.listing, roots, workers)
    if result.errors:
        log.error("%d directories could not be read, refusing to publish:", len(result.errors))
        for message in result.errors[:20]:
            log.error("  %s", message)
        if any(error.split(":", 1)[0] in roots for error in result.errors):
            log.error("top level directories listed by the source: %s", ", ".join(sorted(available)))
        return 1
    if result.duplicates:
        log.warning("skipped %d duplicate files", result.duplicates)

    entries = sorted(
        (build_entry(row) for row in result.files.values()),
        key=lambda e: (e["company"], e["console"], e["title"].lower(), e["id"]),
    )

    previous = read_meta(out_dir / "meta.json") if check_previous else None
    # A schema change means the platform set itself changed on purpose, so
    # the shrink guard (which compares against the old, larger index) is off.
    if previous and previous.get("schema") != SCHEMA_VERSION:
        log.info(
            "previous index schema %s != %s, ignoring shrink guard",
            previous.get("schema"),
            SCHEMA_VERSION,
        )
        previous = None
    previous_total = previous.get("totalFiles") if previous else None
    problems = validate(entries, roots, previous_total, allow_shrink)
    if problems:
        log.error("refusing to publish:")
        for problem in problems:
            log.error("  %s", problem)
        return 1

    counts = Counter(entry["company"] for entry in entries)
    for company, count in sorted(counts.items()):
        log.info("%7d  %s", count, company)
    log.info(
        "%d files in %d directories, %.0fs",
        len(entries),
        result.directories,
        time.monotonic() - started,
    )

    if dry_run:
        log.info("dry run, nothing written")
        return 0
    if write_outputs(entries, out_dir):
        log.info("wrote %s", out_dir)
    else:
        log.info("index unchanged, nothing written")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output directory")
    parser.add_argument(
        "--root",
        action="append",
        dest="roots",
        metavar="NAME",
        help="only crawl this source directory, e.g. Nintendo/Wii (repeatable, implies no shrink check)",
    )
    parser.add_argument("--workers", type=int, default=4, help="parallel requests")
    parser.add_argument("--delay", type=float, default=0.25, help="minimum seconds between requests")
    parser.add_argument("--retries", type=int, default=1, help="adapter retries per request (listing tries up to 3 times)")
    parser.add_argument("--allow-shrink", action="store_true", help="accept a much smaller index")
    parser.add_argument("--dry-run", action="store_true", help="crawl and validate without writing")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    client = Client(retries=args.retries, delay=args.delay)
    return run(
        client,
        tuple(args.roots) if args.roots else ROOTS,
        args.out,
        workers=args.workers,
        allow_shrink=args.allow_shrink,
        dry_run=args.dry_run,
        check_previous=not args.roots,
    )


if __name__ == "__main__":
    sys.exit(main())
