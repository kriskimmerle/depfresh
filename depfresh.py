#!/usr/bin/env python3
"""depfresh — Dependency freshness checker.

Check how stale your Python dependencies are. Query PyPI for each package
to show latest version, days since last release, and flag potentially
abandoned packages.

Zero dependencies (stdlib only). Single file.

Usage:
    depfresh requirements.txt
    depfresh pyproject.toml
    depfresh requirements.txt --check       # CI mode: exit 1 on stale deps
    depfresh requirements.txt --format json  # JSON output
    depfresh requirements.txt --max-age 365  # Flag packages older than 1 year
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Optional


__version__ = "1.0.0"
PROG = "depfresh"

PYPI_URL = "https://pypi.org/pypi/{package}/json"


# ── Data types ────────────────────────────────────────────────────────────────

class Freshness(Enum):
    FRESH = "fresh"           # Updated within threshold
    STALE = "stale"           # Not updated within threshold
    ABANDONED = "abandoned"   # Not updated in 2+ years
    UNKNOWN = "unknown"       # Couldn't reach PyPI
    NOT_FOUND = "not_found"   # Package doesn't exist on PyPI


@dataclass
class PackageInfo:
    """Information about a package from requirements + PyPI."""
    name: str
    original_name: str
    pinned_version: str = ""
    latest_version: str = ""
    latest_release_date: Optional[datetime] = None
    days_since_release: int = 0
    freshness: Freshness = Freshness.UNKNOWN
    upgrade_available: bool = False
    upgrade_type: str = ""     # major, minor, patch
    summary: str = ""
    home_page: str = ""
    error: str = ""


# ── Requirements parsing ──────────────────────────────────────────────────────

def normalize_name(name: str) -> str:
    """Normalize package name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower().strip()


REQ_PATTERN = re.compile(
    r"^(?P<name>[A-Za-z0-9][-A-Za-z0-9_.]*)"
    r"(?:\[(?P<extras>[^\]]+)\])?"
    r"(?:\s*@\s*(?P<url>\S+))?"
    r"(?P<constraints>(?:\s*(?:~=|===?|!=|>=?|<=?)\s*[^\s,;]+\s*,?\s*)*)"
    r"(?:\s*;\s*(?P<markers>.+))?"
    r"$"
)

CONSTRAINT_PATTERN = re.compile(r"(~=|===?|!=|>=?|<=?)\s*([^\s,]+)")


def parse_requirement_line(line: str) -> Optional[tuple[str, str, str]]:
    """Parse a requirement line. Returns (original_name, normalized_name, version) or None."""
    line = line.split("#")[0].strip()
    if not line or line.startswith("-") or line.startswith("--"):
        return None

    m = REQ_PATTERN.match(line)
    if not m:
        return None

    name = m.group("name")
    constraints_str = m.group("constraints") or ""
    constraints = CONSTRAINT_PATTERN.findall(constraints_str)

    version = ""
    if constraints:
        # Use the first == or >= version as the pinned version
        for op, ver in constraints:
            if op == "==":
                version = ver
                break
        if not version:
            _, version = constraints[0]

    return name, normalize_name(name), version


def parse_requirements_file(content: str) -> list[tuple[str, str, str]]:
    """Parse requirements.txt content."""
    packages = []
    for line in content.splitlines():
        result = parse_requirement_line(line)
        if result:
            packages.append(result)
    return packages


def parse_pyproject_dependencies(content: str) -> list[tuple[str, str, str]]:
    """Parse dependencies from pyproject.toml."""
    packages = []
    in_deps = False

    for line in content.splitlines():
        stripped = line.strip()

        if re.match(r"^dependencies\s*=\s*\[", stripped):
            in_deps = True
            if "]" in stripped.split("[", 1)[1]:
                deps_str = stripped.split("[", 1)[1].rsplit("]", 1)[0]
                for dep in deps_str.split(","):
                    dep = dep.strip().strip("'\"")
                    if dep:
                        result = parse_requirement_line(dep)
                        if result:
                            packages.append(result)
                in_deps = False
            continue

        if in_deps:
            if "]" in stripped:
                in_deps = False
                before = stripped.split("]")[0].strip().strip(",").strip("'\"")
                if before:
                    result = parse_requirement_line(before)
                    if result:
                        packages.append(result)
                continue
            dep = stripped.strip(",").strip("'\"")
            if dep:
                result = parse_requirement_line(dep)
                if result:
                    packages.append(result)

    return packages


def load_packages(path: str) -> list[tuple[str, str, str]]:
    """Load packages from a file."""
    if path == "-":
        content = sys.stdin.read()
        return parse_requirements_file(content)

    p = Path(path)
    if not p.exists():
        print(f"Error: File not found: {path}", file=sys.stderr)
        sys.exit(1)

    content = p.read_text(encoding="utf-8")
    name = p.name.lower()

    if "pyproject" in name and name.endswith(".toml"):
        return parse_pyproject_dependencies(content)
    return parse_requirements_file(content)


# ── PyPI queries ──────────────────────────────────────────────────────────────

def query_pypi(package_name: str, timeout: int = 10) -> PackageInfo:
    """Query PyPI for package information."""
    info = PackageInfo(
        name=normalize_name(package_name),
        original_name=package_name,
    )

    url = PYPI_URL.format(package=urllib.parse.quote(package_name))

    try:
        ctx = ssl.create_default_context()
        req = urllib.request.Request(url, headers={
            "User-Agent": f"depfresh/{__version__}",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))

    except urllib.error.HTTPError as e:
        if e.code == 404:
            info.freshness = Freshness.NOT_FOUND
            info.error = "Package not found on PyPI"
        else:
            info.error = f"HTTP {e.code}"
        return info
    except Exception as e:
        info.error = str(e)
        return info

    # Extract info
    pkg_info = data.get("info", {})
    info.latest_version = pkg_info.get("version", "")
    info.summary = pkg_info.get("summary", "") or ""
    info.home_page = (pkg_info.get("home_page", "")
                      or pkg_info.get("project_url", "")
                      or "")

    # Get project URLs for homepage
    project_urls = pkg_info.get("project_urls") or {}
    if not info.home_page:
        for key in ("Homepage", "Home", "Source", "Repository", "GitHub"):
            if key in project_urls:
                info.home_page = project_urls[key]
                break

    # Find latest release date
    releases = data.get("releases", {})
    if info.latest_version and info.latest_version in releases:
        release_files = releases[info.latest_version]
        if release_files:
            # Use upload_time of the first file
            upload_time = release_files[0].get("upload_time_iso_8601")
            if not upload_time:
                upload_time = release_files[0].get("upload_time")
            if upload_time:
                try:
                    # Handle both formats
                    upload_time = upload_time.replace("Z", "+00:00")
                    if "+" not in upload_time and "T" in upload_time:
                        upload_time += "+00:00"
                    info.latest_release_date = datetime.fromisoformat(upload_time)
                except (ValueError, TypeError):
                    pass

    # Calculate days since release
    if info.latest_release_date:
        now = datetime.now(timezone.utc)
        if info.latest_release_date.tzinfo is None:
            from datetime import timezone as tz
            info.latest_release_date = info.latest_release_date.replace(tzinfo=tz.utc)
        delta = now - info.latest_release_date
        info.days_since_release = delta.days

    return info


def assess_freshness(info: PackageInfo, max_age_days: int = 540,
                     abandoned_days: int = 730) -> None:
    """Assess freshness based on release age."""
    if info.freshness == Freshness.NOT_FOUND:
        return

    if not info.latest_release_date:
        info.freshness = Freshness.UNKNOWN
        return

    if info.days_since_release >= abandoned_days:
        info.freshness = Freshness.ABANDONED
    elif info.days_since_release >= max_age_days:
        info.freshness = Freshness.STALE
    else:
        info.freshness = Freshness.FRESH


def check_upgrade(info: PackageInfo, pinned_version: str) -> None:
    """Check if an upgrade is available."""
    if not pinned_version or not info.latest_version:
        return
    if pinned_version == info.latest_version:
        return

    info.pinned_version = pinned_version
    info.upgrade_available = True

    # Determine upgrade type
    old_parts = pinned_version.split(".")
    new_parts = info.latest_version.split(".")

    try:
        old_major = int(old_parts[0]) if old_parts else 0
        new_major = int(new_parts[0]) if new_parts else 0
        old_minor = int(old_parts[1]) if len(old_parts) > 1 else 0
        new_minor = int(new_parts[1]) if len(new_parts) > 1 else 0

        if new_major > old_major:
            info.upgrade_type = "major"
        elif new_minor > old_minor:
            info.upgrade_type = "minor"
        else:
            info.upgrade_type = "patch"
    except (ValueError, IndexError):
        info.upgrade_type = "unknown"


def check_packages(packages: list[tuple[str, str, str]],
                   max_age_days: int = 540,
                   abandoned_days: int = 730,
                   workers: int = 8,
                   timeout: int = 10,
                   progress: bool = True) -> list[PackageInfo]:
    """Check all packages against PyPI."""
    results = []
    total = len(packages)
    checked = 0

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {}
        for orig_name, norm_name, version in packages:
            future = executor.submit(query_pypi, norm_name, timeout)
            futures[future] = (orig_name, norm_name, version)

        for future in as_completed(futures):
            orig_name, norm_name, version = futures[future]
            checked += 1

            try:
                info = future.result()
            except Exception as e:
                info = PackageInfo(name=norm_name, original_name=orig_name, error=str(e))

            info.original_name = orig_name
            info.pinned_version = version

            assess_freshness(info, max_age_days, abandoned_days)
            if version:
                check_upgrade(info, version)

            results.append(info)

            if progress and sys.stderr.isatty():
                sys.stderr.write(f"\r  Checking: {checked}/{total}")
                sys.stderr.flush()

    if progress and sys.stderr.isatty():
        sys.stderr.write("\r" + " " * 40 + "\r")
        sys.stderr.flush()

    # Sort: abandoned first, then stale, then fresh
    priority = {
        Freshness.ABANDONED: 0,
        Freshness.STALE: 1,
        Freshness.NOT_FOUND: 2,
        Freshness.UNKNOWN: 3,
        Freshness.FRESH: 4,
    }
    results.sort(key=lambda r: (priority.get(r.freshness, 5), -r.days_since_release))

    return results


# ── Output formatting ─────────────────────────────────────────────────────────

USE_COLOR = sys.stdout.isatty()

def _c(code: str, text: str) -> str:
    if not USE_COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"

def green(t: str) -> str: return _c("32", t)
def red(t: str) -> str: return _c("31", t)
def yellow(t: str) -> str: return _c("33", t)
def cyan(t: str) -> str: return _c("36", t)
def bold(t: str) -> str: return _c("1", t)
def dim(t: str) -> str: return _c("2", t)


def days_to_human(days: int) -> str:
    """Convert days to human-readable duration."""
    if days < 30:
        return f"{days}d"
    elif days < 365:
        months = days // 30
        return f"{months}mo"
    else:
        years = days / 365.25
        return f"{years:.1f}y"


def freshness_display(f: Freshness) -> tuple[str, str]:
    """Return (icon, colored_label) for freshness."""
    return {
        Freshness.FRESH: (green("✓"), green("fresh")),
        Freshness.STALE: (yellow("⚠"), yellow("stale")),
        Freshness.ABANDONED: (red("✗"), red("abandoned")),
        Freshness.NOT_FOUND: (red("?"), red("not found")),
        Freshness.UNKNOWN: (dim("?"), dim("unknown")),
    }[f]


def format_text(results: list[PackageInfo], verbose: bool = False,
                show_fresh: bool = False) -> str:
    """Format results as human-readable text."""
    lines = []
    lines.append(bold(f"{PROG} v{__version__}"))
    lines.append("")

    abandoned = [r for r in results if r.freshness == Freshness.ABANDONED]
    stale = [r for r in results if r.freshness == Freshness.STALE]
    not_found = [r for r in results if r.freshness == Freshness.NOT_FOUND]
    fresh = [r for r in results if r.freshness == Freshness.FRESH]
    unknown = [r for r in results if r.freshness == Freshness.UNKNOWN]

    upgrades = [r for r in results if r.upgrade_available]
    major_upgrades = [r for r in upgrades if r.upgrade_type == "major"]

    if abandoned:
        lines.append(red(bold("⚠ POTENTIALLY ABANDONED (no release in 2+ years)")))
        lines.append(red("─" * 60))
        for r in abandoned:
            age = days_to_human(r.days_since_release)
            lines.append(f"  {red('✗')} {bold(r.original_name)} — last release {red(age)} ago")
            date_str = r.latest_release_date.strftime("%Y-%m-%d") if r.latest_release_date else "?"
            lines.append(f"    {dim(f'Latest: {r.latest_version}')} "
                        f"{dim(f'({date_str})')}")
            if verbose and r.summary:
                lines.append(f"    {dim(r.summary[:80])}")
        lines.append("")

    if stale:
        lines.append(yellow(bold(f"⚠ STALE ({len(stale)} packages)")))
        lines.append(yellow("─" * 60))
        for r in stale:
            age = days_to_human(r.days_since_release)
            lines.append(f"  {yellow('⚠')} {bold(r.original_name)} — last release {yellow(age)} ago")
            if r.upgrade_available:
                lines.append(f"    {dim(f'{r.pinned_version} → {r.latest_version} ({r.upgrade_type})')}")
            elif verbose:
                lines.append(f"    {dim(f'Latest: {r.latest_version}')}")
        lines.append("")

    if not_found:
        lines.append(red(bold(f"? NOT FOUND ON PYPI ({len(not_found)})")))
        lines.append(red("─" * 60))
        for r in not_found:
            lines.append(f"  {red('?')} {bold(r.original_name)}")
        lines.append("")

    if major_upgrades:
        lines.append(cyan(bold(f"↑ MAJOR UPGRADES AVAILABLE ({len(major_upgrades)})")))
        lines.append(cyan("─" * 60))
        for r in major_upgrades:
            lines.append(f"  {cyan('↑')} {bold(r.original_name)}: "
                        f"{r.pinned_version} → {r.latest_version}")
        lines.append("")

    if show_fresh and fresh:
        lines.append(green(bold(f"✓ FRESH ({len(fresh)})")))
        lines.append(green("─" * 60))
        for r in fresh:
            age = days_to_human(r.days_since_release)
            upgrade = ""
            if r.upgrade_available:
                upgrade = f" {dim(f'({r.pinned_version} → {r.latest_version})')}"
            lines.append(f"  {green('✓')} {r.original_name} — {dim(age)} ago{upgrade}")
        lines.append("")

    # Summary
    lines.append(dim("─" * 60))
    total = len(results)
    parts = []
    if fresh: parts.append(green(f"✓ {len(fresh)} fresh"))
    if stale: parts.append(yellow(f"⚠ {len(stale)} stale"))
    if abandoned: parts.append(red(f"✗ {len(abandoned)} abandoned"))
    if not_found: parts.append(red(f"? {len(not_found)} not found"))
    if unknown: parts.append(dim(f"? {len(unknown)} unknown"))

    lines.append(f"{total} packages: {', '.join(parts)}")

    if upgrades:
        lines.append(f"Upgrades available: {len(upgrades)} ({len(major_upgrades)} major)")

    problem_count = len(abandoned) + len(stale) + len(not_found)
    if problem_count == 0:
        lines.append(green("All dependencies are fresh ✓"))
    else:
        lines.append(yellow(f"{problem_count} package{'s' if problem_count != 1 else ''} need attention"))

    return "\n".join(lines)


def format_json(results: list[PackageInfo]) -> str:
    """Format results as JSON."""
    data = {
        "version": __version__,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "packages": [
            {
                "name": r.name,
                "original_name": r.original_name,
                "pinned_version": r.pinned_version or None,
                "latest_version": r.latest_version or None,
                "latest_release_date": (r.latest_release_date.isoformat()
                                        if r.latest_release_date else None),
                "days_since_release": r.days_since_release,
                "freshness": r.freshness.value,
                "upgrade_available": r.upgrade_available,
                "upgrade_type": r.upgrade_type or None,
                "summary": r.summary or None,
                "home_page": r.home_page or None,
                "error": r.error or None,
            }
            for r in results
        ],
        "summary": {
            "total": len(results),
            "fresh": sum(1 for r in results if r.freshness == Freshness.FRESH),
            "stale": sum(1 for r in results if r.freshness == Freshness.STALE),
            "abandoned": sum(1 for r in results if r.freshness == Freshness.ABANDONED),
            "not_found": sum(1 for r in results if r.freshness == Freshness.NOT_FOUND),
            "unknown": sum(1 for r in results if r.freshness == Freshness.UNKNOWN),
            "upgrades_available": sum(1 for r in results if r.upgrade_available),
            "major_upgrades": sum(1 for r in results if r.upgrade_type == "major"),
        },
    }
    return json.dumps(data, indent=2)


def format_markdown(results: list[PackageInfo]) -> str:
    """Format results as markdown table."""
    lines = []
    lines.append("## Dependency Freshness Report")
    lines.append("")

    abandoned = [r for r in results if r.freshness == Freshness.ABANDONED]
    stale = [r for r in results if r.freshness == Freshness.STALE]

    if abandoned:
        lines.append("> ⚠️ **Potentially abandoned packages detected** — consider finding alternatives")
        lines.append("")
        for r in abandoned:
            lines.append(f"> - **{r.original_name}** — no release in {days_to_human(r.days_since_release)}")
        lines.append("")

    lines.append("| Package | Pinned | Latest | Last Release | Status | Upgrade |")
    lines.append("|---------|--------|--------|-------------|--------|---------|")

    for r in results:
        status_emoji = {
            Freshness.FRESH: "🟢",
            Freshness.STALE: "🟡",
            Freshness.ABANDONED: "🔴",
            Freshness.NOT_FOUND: "❓",
            Freshness.UNKNOWN: "❓",
        }.get(r.freshness, "❓")

        date_str = (r.latest_release_date.strftime("%Y-%m-%d")
                    if r.latest_release_date else "—")
        age = days_to_human(r.days_since_release) if r.days_since_release else "—"
        upgrade = f"{r.pinned_version}→{r.latest_version}" if r.upgrade_available else "—"

        lines.append(
            f"| **{r.original_name}** "
            f"| {r.pinned_version or '—'} "
            f"| {r.latest_version or '—'} "
            f"| {date_str} ({age}) "
            f"| {status_emoji} {r.freshness.value} "
            f"| {upgrade} |"
        )

    lines.append("")
    total = len(results)
    fresh_count = sum(1 for r in results if r.freshness == Freshness.FRESH)
    lines.append(f"**{total} packages checked:** "
                f"🟢 {fresh_count} fresh, "
                f"🟡 {len(stale)} stale, "
                f"🔴 {len(abandoned)} abandoned")

    return "\n".join(lines)


# ── Main ──────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Check how stale your Python dependencies are.",
        epilog=(
            "Examples:\n"
            "  %(prog)s requirements.txt                  Check freshness\n"
            "  %(prog)s pyproject.toml                     Works with pyproject.toml too\n"
            "  %(prog)s requirements.txt --check           CI mode (exit 1 on stale/abandoned)\n"
            "  %(prog)s requirements.txt --max-age 365     Flag packages >1 year old\n"
            "  %(prog)s requirements.txt --format json     JSON output\n"
            "  %(prog)s requirements.txt --markdown        Markdown for PRs\n"
            "  %(prog)s requirements.txt -v                Show all packages including fresh\n"
            "  cat requirements.txt | %(prog)s -           Read from stdin\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument("file", help="Requirements file (or - for stdin)")

    parser.add_argument(
        "--format", choices=["text", "json", "markdown"], default="text",
        help="Output format (default: text)"
    )
    parser.add_argument(
        "--markdown", action="store_true",
        help="Shorthand for --format markdown"
    )
    parser.add_argument(
        "--check", action="store_true",
        help="CI mode: exit 1 if any stale or abandoned packages"
    )
    parser.add_argument(
        "--check-abandoned", action="store_true",
        help="CI mode: exit 1 only on abandoned packages"
    )
    parser.add_argument(
        "--max-age", type=int, default=540,
        help="Days before a package is considered stale (default: 540 / 18 months)"
    )
    parser.add_argument(
        "--abandoned-age", type=int, default=730,
        help="Days before a package is considered abandoned (default: 730 / 2 years)"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Show all packages including fresh ones"
    )
    parser.add_argument(
        "--timeout", type=int, default=10,
        help="PyPI request timeout in seconds (default: 10)"
    )
    parser.add_argument(
        "--workers", "-w", type=int, default=8,
        help="Concurrent workers (default: 8)"
    )
    parser.add_argument(
        "--no-color", action="store_true",
        help="Disable colored output"
    )
    parser.add_argument(
        "--no-progress", action="store_true",
        help="Disable progress indicator"
    )

    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    return parser


def main(argv: list[str] | None = None) -> int:
    global USE_COLOR

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.no_color:
        USE_COLOR = False
    if args.markdown:
        args.format = "markdown"

    # Load packages
    packages = load_packages(args.file)
    if not packages:
        print("No packages found in file", file=sys.stderr)
        return 0

    if not args.no_progress:
        print(f"Checking {len(packages)} packages against PyPI...", file=sys.stderr)

    # Check
    results = check_packages(
        packages,
        max_age_days=args.max_age,
        abandoned_days=args.abandoned_age,
        workers=args.workers,
        timeout=args.timeout,
        progress=not args.no_progress,
    )

    # Output
    if args.format == "json":
        print(format_json(results))
    elif args.format == "markdown":
        print(format_markdown(results))
    else:
        print(format_text(results, verbose=args.verbose, show_fresh=args.verbose))

    # CI checks
    abandoned_count = sum(1 for r in results if r.freshness == Freshness.ABANDONED)
    stale_count = sum(1 for r in results if r.freshness == Freshness.STALE)

    if args.check and (abandoned_count > 0 or stale_count > 0):
        return 1
    if args.check_abandoned and abandoned_count > 0:
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
