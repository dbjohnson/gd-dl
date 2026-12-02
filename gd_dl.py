#!/usr/bin/env python3
"""Download VBR MP3 tracks for Grateful Dead shows from the Internet Archive."""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import hashlib
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Iterable

DEFAULT_OUTPUT_DIR = Path.home() / "Music" / "Grateful Dead"
DEFAULT_JOBS = 4
DEFAULT_TIMEOUT = 60
DEFAULT_RETRIES = 3
CHUNK_SIZE = 64 * 1024
USER_AGENT = "gd-dl/1.0 (+https://archive.org)"

RETRYABLE_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}
VALID_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,200}$")
INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
NATURAL_SORT_RE = re.compile(r"(\d+)")


@dataclasses.dataclass(frozen=True)
class TrackFile:
    name: str
    size: int | None
    md5: str | None
    title: str | None
    track: str | None
    length: str | None
    bitrate: str | None


@dataclasses.dataclass(frozen=True)
class ShowInfo:
    identifier: str
    title: str
    date: str | None
    venue: str | None
    coverage: str | None
    tracks: list[TrackFile]
    skipped_private_count: int = 0

    @property
    def total_bytes(self) -> int:
        return sum(t.size or 0 for t in self.tracks)


@dataclasses.dataclass(frozen=True)
class DownloadResult:
    track: TrackFile
    dest: Path
    status: str  # "downloaded", "skipped", "failed"
    bytes_written: int = 0
    error: str | None = None


def parse_identifier(raw: str) -> str:
    """Extract an Internet Archive item identifier from a URL or bare identifier."""
    value = raw.strip()
    if not value:
        raise ValueError("Empty identifier or URL")

    if "://" in value or value.startswith("archive.org/") or value.startswith("www.archive.org/"):
        url = value if "://" in value else f"https://{value}"
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        if host not in {"archive.org", "www.archive.org"}:
            raise ValueError(f"Unsupported host '{host}'; expected archive.org")

        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 2 or parts[0] not in {"details", "download", "metadata", "embed"}:
            raise ValueError(
                f"Could not find item identifier in URL path '{parsed.path}'"
            )
        identifier = urllib.parse.unquote(parts[1])
    else:
        identifier = value

    if not VALID_IDENTIFIER_RE.match(identifier) or ".." in identifier:
        raise ValueError(f"Invalid Internet Archive identifier: '{identifier}'")
    return identifier


def sanitize_filename(name: str, fallback: str = "untitled") -> str:
    """Sanitize a string for safe use as a single path component."""
    cleaned = re.sub(r"\s*-+>\s*$", "", name)
    cleaned = re.sub(r"\s*-+>\s*", " - ", cleaned)
    cleaned = INVALID_FILENAME_CHARS_RE.sub("_", cleaned).strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned


def natural_sort_key(text: str) -> list[int | str]:
    """Return a sort key that orders embedded integers numerically."""
    return [int(part) if part.isdigit() else part.lower() for part in NATURAL_SORT_RE.split(text)]


def format_bytes(num_bytes: int) -> str:
    """Format byte counts in human-readable units."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def _is_truthy_flag(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return False


def _first_str(value: object) -> str | None:
    if isinstance(value, list) and value:
        value = value[0]
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def parse_show_metadata(identifier: str, payload: dict) -> ShowInfo:
    """Parse Internet Archive /metadata/<id> JSON and extract VBR MP3 tracks."""
    if not payload or not isinstance(payload, dict) or not payload.get("files"):
        raise ValueError(f"No metadata or files found for identifier '{identifier}'")

    meta = payload.get("metadata") or {}
    title = _first_str(meta.get("title")) or identifier
    date = _first_str(meta.get("date"))
    if date and len(date) >= 10:
        date = date[:10]
    venue = _first_str(meta.get("venue"))
    coverage = _first_str(meta.get("coverage"))

    tracks: list[TrackFile] = []
    skipped_private = 0
    for entry in payload.get("files", []):
        if not isinstance(entry, dict):
            continue
        fmt = (_first_str(entry.get("format")) or "").lower()
        name = _first_str(entry.get("name"))
        if fmt != "vbr mp3" or not name or not name.lower().endswith(".mp3"):
            continue
        if _is_truthy_flag(entry.get("private")):
            skipped_private += 1
            continue

        tracks.append(
            TrackFile(
                name=name,
                size=_parse_int(entry.get("size")),
                md5=_first_str(entry.get("md5")),
                title=_first_str(entry.get("title")),
                track=_first_str(entry.get("track")),
                length=_first_str(entry.get("length")),
                bitrate=_first_str(entry.get("bitrate")),
            )
        )

    tracks.sort(key=lambda t: natural_sort_key(t.name))
    return ShowInfo(
        identifier=identifier,
        title=title,
        date=date,
        venue=venue,
        coverage=coverage,
        tracks=tracks,
        skipped_private_count=skipped_private,
    )


def build_show_dirname(show: ShowInfo, id_only: bool = False) -> str:
    """Build a readable, collision-free folder name for a show."""
    if id_only:
        return sanitize_filename(show.identifier)

    parts: list[str] = []
    if show.date:
        parts.append(show.date)
    if show.venue:
        parts.append(show.venue)

    if parts:
        label = " - ".join(parts)
        return sanitize_filename(f"{label} [{show.identifier}]")
    return sanitize_filename(show.identifier)


def build_track_filenames(tracks: list[TrackFile], rename_by_title: bool = False) -> list[str]:
    """Determine unique, safe output filenames for each track."""
    used: set[str] = set()
    result: list[str] = []
    width = max(2, len(str(len(tracks))))

    for idx, track in enumerate(tracks, start=1):
        if rename_by_title and track.title:
            base = sanitize_filename(f"{idx:0{width}d} - {track.title}")
            candidate = f"{base}.mp3"
        else:
            raw_base = os.path.basename(track.name.replace("\\", "/"))
            candidate = sanitize_filename(raw_base, fallback=f"track_{idx:0{width}d}.mp3")
            if not candidate.lower().endswith(".mp3"):
                candidate = f"{candidate}.mp3"

        stem, ext = os.path.splitext(candidate)
        final = candidate
        suffix = 2
        while final.lower() in used:
            final = f"{stem}_{suffix}{ext}"
            suffix += 1
        used.add(final.lower())
        result.append(final)

    return result


def build_download_url(identifier: str, track_name: str) -> str:
    """Build the public Internet Archive download URL for a file."""
    encoded_id = urllib.parse.quote(identifier, safe="")
    encoded_name = urllib.parse.quote(track_name.lstrip("/"), safe="/")
    return f"https://archive.org/download/{encoded_id}/{encoded_name}"


def fetch_json(url: str, timeout: int = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES) -> dict:
    """Fetch and parse a JSON document from archive.org with retry on transient errors."""
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
            return json.loads(data.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in RETRYABLE_HTTP_CODES and attempt < retries:
                time.sleep(1.5 * (2**attempt))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(1.5 * (2**attempt))
                continue
            raise
    assert last_error is not None
    raise last_error


def fetch_show(identifier: str, timeout: int = DEFAULT_TIMEOUT) -> ShowInfo:
    """Fetch metadata for an Internet Archive show."""
    url = f"https://archive.org/metadata/{urllib.parse.quote(identifier, safe='')}"
    payload = fetch_json(url, timeout=timeout)
    return parse_show_metadata(identifier, payload)


def file_md5(path: Path) -> str:
    """Compute the hex MD5 digest of a local file."""
    hasher = hashlib.md5()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def is_already_complete(dest: Path, track: TrackFile) -> bool:
    """Check whether a local file already matches the expected track size and MD5."""
    if not dest.is_file():
        return False
    local_size = dest.stat().st_size
    if track.size is not None and local_size != track.size:
        return False
    if track.md5:
        return file_md5(dest).lower() == track.md5.lower()
    return local_size > 0


def download_track(
    identifier: str,
    track: TrackFile,
    dest: Path,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    force: bool = False,
) -> DownloadResult:
    """Download a single VBR MP3 track atomically with MD5 verification."""
    if not force and is_already_complete(dest, track):
        return DownloadResult(
            track=track,
            dest=dest,
            status="skipped",
            bytes_written=dest.stat().st_size,
        )

    url = build_download_url(identifier, track.name)
    part_path = dest.with_name(f".{dest.name}.part")
    last_error = "Unknown download error"

    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            hasher = hashlib.md5()
            written = 0
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                with part_path.open("wb") as out:
                    while True:
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        out.write(chunk)
                        hasher.update(chunk)
                        written += len(chunk)

            if track.size is not None and written != track.size:
                raise IOError(
                    f"Size mismatch for {track.name}: got {written} bytes, expected {track.size}"
                )
            if track.md5 and hasher.hexdigest().lower() != track.md5.lower():
                raise IOError(
                    f"MD5 mismatch for {track.name}: got {hasher.hexdigest()}, expected {track.md5}"
                )

            os.replace(part_path, dest)
            return DownloadResult(
                track=track,
                dest=dest,
                status="downloaded",
                bytes_written=written,
            )
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}: {exc.reason}"
            _safe_unlink(part_path)
            if exc.code in {401, 403, 404}:
                break
            if exc.code in RETRYABLE_HTTP_CODES and attempt < retries:
                time.sleep(1.5 * (2**attempt))
                continue
            break
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
            last_error = str(exc)
            _safe_unlink(part_path)
            if attempt < retries:
                time.sleep(1.5 * (2**attempt))
                continue
            break

    return DownloadResult(track=track, dest=dest, status="failed", error=last_error)


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def search_shows(query: str, limit: int = 15, timeout: int = DEFAULT_TIMEOUT) -> list[dict]:
    """Search Internet Archive's GratefulDead collection by date or free-text query."""
    cleaned = query.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        ia_query = f"collection:GratefulDead AND date:{cleaned}"
    elif re.fullmatch(r"\d{4}-\d{2}", cleaned):
        ia_query = f"collection:GratefulDead AND date:{cleaned}-*"
    elif re.fullmatch(r"\d{4}", cleaned):
        ia_query = f"collection:GratefulDead AND year:{cleaned}"
    else:
        ia_query = f"collection:GratefulDead AND ({cleaned})"

    params = urllib.parse.urlencode(
        {
            "q": ia_query,
            "fl[]": ["identifier", "date", "venue", "title", "downloads"],
            "sort[]": "downloads desc",
            "rows": str(limit),
            "page": "1",
            "output": "json",
        },
        doseq=True,
    )
    url = f"https://archive.org/advancedsearch.php?{params}"
    payload = fetch_json(url, timeout=timeout)
    return payload.get("response", {}).get("docs", [])


def print_show_summary(show: ShowInfo, filenames: list[str], dest_dir: Path | None = None) -> None:
    """Print show metadata and VBR MP3 track listing."""
    header = show.title
    if show.coverage and show.coverage not in header:
        header = f"{header} ({show.coverage})"
    print(f"Show: {header}")
    print(f"ID:   {show.identifier}")
    if dest_dir is not None:
        print(f"Dir:  {dest_dir}")
    print(f"Tracks: {len(show.tracks)} VBR MP3 files ({format_bytes(show.total_bytes)})")
    if show.skipped_private_count:
        print(
            f"Note: skipped {show.skipped_private_count} private/restricted MP3 file(s)"
        )
    for idx, (track, fname) in enumerate(zip(show.tracks, filenames), start=1):
        size_str = format_bytes(track.size) if track.size is not None else "?"
        length_str = track.length or ""
        title_str = f" — {track.title}" if track.title else ""
        meta_parts = [p for p in (length_str, size_str) if p]
        meta_str = f" ({', '.join(meta_parts)})" if meta_parts else ""
        print(f"  {idx:2d}. {fname}{title_str}{meta_str}")


def download_show(
    show: ShowInfo,
    output_root: Path,
    *,
    jobs: int = DEFAULT_JOBS,
    id_only: bool = False,
    rename_by_title: bool = False,
    dry_run: bool = False,
    force: bool = False,
    timeout: int = DEFAULT_TIMEOUT,
) -> int:
    """Download all VBR MP3 files for a show. Returns number of failed tracks."""
    if not show.tracks:
        if show.skipped_private_count:
            print(
                f"No publicly downloadable VBR MP3 files for '{show.identifier}' "
                f"({show.skipped_private_count} marked private).",
                file=sys.stderr,
            )
        else:
            print(f"No VBR MP3 files found for '{show.identifier}'.", file=sys.stderr)
        return 1

    show_dir = output_root / build_show_dirname(show, id_only=id_only)
    filenames = build_track_filenames(show.tracks, rename_by_title=rename_by_title)

    if dry_run:
        print_show_summary(show, filenames, dest_dir=show_dir)
        return 0

    show_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"\n==> {show.title}\n"
        f"    {len(show.tracks)} VBR MP3 tracks ({format_bytes(show.total_bytes)}) -> {show_dir}"
    )

    lock = threading.Lock()
    completed = 0
    downloaded_count = 0
    skipped_count = 0
    failed_results: list[DownloadResult] = []
    total = len(show.tracks)

    def _worker(track: TrackFile, filename: str) -> DownloadResult:
        dest = show_dir / filename
        res = download_track(
            show.identifier,
            track,
            dest,
            timeout=timeout,
            force=force,
        )
        return res

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        future_map = {
            pool.submit(_worker, track, fname): (idx, fname)
            for idx, (track, fname) in enumerate(zip(show.tracks, filenames), start=1)
        }
        for future in concurrent.futures.as_completed(future_map):
            idx, fname = future_map[future]
            res = future.result()
            with lock:
                completed += 1
                if res.status == "downloaded":
                    downloaded_count += 1
                    print(
                        f"  [{completed:2d}/{total:2d}] OK   {fname} "
                        f"({format_bytes(res.bytes_written)})",
                        flush=True,
                    )
                elif res.status == "skipped":
                    skipped_count += 1
                    print(
                        f"  [{completed:2d}/{total:2d}] SKIP {fname} (already verified)",
                        flush=True,
                    )
                else:
                    failed_results.append(res)
                    print(
                        f"  [{completed:2d}/{total:2d}] FAIL {fname}: {res.error}",
                        file=sys.stderr,
                        flush=True,
                    )

    print(
        f"Done: {downloaded_count} downloaded, {skipped_count} skipped, "
        f"{len(failed_results)} failed."
    )
    return len(failed_results)


def read_targets_from_file(path: Path) -> list[str]:
    """Read URLs or identifiers from a text file (ignoring blank lines and # comments)."""
    targets: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        targets.append(line)
    return targets


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gd-dl",
        description="Download VBR MP3 tracks for Grateful Dead shows from archive.org.",
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="Internet Archive show URLs or identifiers",
    )
    parser.add_argument(
        "-f",
        "--from-file",
        type=Path,
        help="Read additional show URLs or identifiers from a text file (one per line)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Output root directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=DEFAULT_JOBS,
        help=f"Concurrent track downloads (default: {DEFAULT_JOBS})",
    )
    parser.add_argument(
        "--id-only",
        action="store_true",
        help="Name show folders using only the Internet Archive identifier",
    )
    parser.add_argument(
        "--rename",
        action="store_true",
        help="Rename MP3 files as '01 - Track Title.mp3' instead of archive filenames",
    )
    parser.add_argument(
        "--dry-run",
        "--list",
        dest="dry_run",
        action="store_true",
        help="List VBR MP3 tracks and total size without downloading",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download files even if they already exist and match checksum",
    )
    parser.add_argument(
        "--search",
        metavar="QUERY",
        help="Search archive.org GratefulDead collection (e.g. '1973-11-11' or 'Winterland 1973')",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=15,
        help="Maximum search results to display with --search (default: 15)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"Network timeout in seconds (default: {DEFAULT_TIMEOUT})",
    )
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.search:
        try:
            docs = search_shows(args.search, limit=args.limit, timeout=args.timeout)
        except Exception as exc:
            print(f"Search failed: {exc}", file=sys.stderr)
            return 1
        if not docs:
            print(f"No Grateful Dead shows matched '{args.search}'.")
            return 0
        for doc in docs:
            ident = doc.get("identifier", "")
            date = str(doc.get("date", ""))[:10]
            venue = doc.get("venue") or doc.get("title") or ""
            downloads = doc.get("downloads", 0)
            print(f"{date or '????-??-??'}  {ident}  ({venue}) [{downloads} downloads]")
        return 0

    raw_targets = list(args.targets)
    if args.from_file:
        try:
            raw_targets.extend(read_targets_from_file(args.from_file))
        except OSError as exc:
            print(f"Could not read '{args.from_file}': {exc}", file=sys.stderr)
            return 1

    if not raw_targets:
        parser.print_help(sys.stderr)
        return 2

    identifiers: list[str] = []
    seen: set[str] = set()
    for raw in raw_targets:
        try:
            ident = parse_identifier(raw)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if ident not in seen:
            seen.add(ident)
            identifiers.append(ident)

    total_failures = 0
    for ident in identifiers:
        try:
            show = fetch_show(ident, timeout=args.timeout)
        except Exception as exc:
            print(f"Failed to fetch metadata for '{ident}': {exc}", file=sys.stderr)
            total_failures += 1
            continue

        failures = download_show(
            show,
            args.output.expanduser(),
            jobs=args.jobs,
            id_only=args.id_only,
            rename_by_title=args.rename,
            dry_run=args.dry_run,
            force=args.force,
            timeout=args.timeout,
        )
        total_failures += failures

    return 0 if total_failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
