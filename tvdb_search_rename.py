#!/usr/bin/env python3
"""Find a TV series on TheTVDB and rename matching episode files with tvnamer.

The script uses tvnamer's filename parser to identify episode files. It infers
the series name from those files or accepts one through --name, searches
TheTVDB's public website search, and starts tvnamer with the resulting series
ID.

A personally created TVDB API key is not needed for the search. If multiple
series match, the script lists the results and asks which ID to use. Unless
--batch is specified, tvnamer asks before renaming each file. Use --dry-run to
preview proposed filenames without changing any files.

Examples:
    python3 tvdb_search_rename.py /path/to/episodes --dry-run
    python3 tvdb_search_rename.py /path/to/episodes --name "Example Series" --batch
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def infer_series(paths):
    """Infer the most likely series name from episode filenames.

    Each file is parsed using tvnamer's own filename parser. The most common
    parsed name is selected. If no name is found or multiple names are tied,
    raise an error so the caller can ask the user to provide --name.

    Args:
        paths: Paths to files that tvnamer recognized as episodes.

    Returns:
        The most frequently parsed series name.

    Raises:
        RuntimeError: If no series name is found, the most common names are
            tied, or tvnamer cannot be imported.
    """
    # Import from the checkout so inference uses the same parser as tvnamer.
    try:
        from tvnamer.files import FileParser
        from tvnamer.tvnamer_exceptions import InvalidFilename
    except ImportError as error:
        raise RuntimeError("Run this script with tvnamer's Python environment") from error

    # Count parsed names rather than trusting a single possibly unusual filename.
    names = Counter()
    # Parse every candidate file and tally each usable series title.
    for path in paths:
        try:
            name = FileParser(path).parse().seriesname
        except (InvalidFilename, ValueError, OSError):
            continue
        # Nameless episode patterns cannot contribute to series inference.
        if name:
            names[name] += 1

    # Fail early when none of the files supplied a series title.
    if not names:
        raise RuntimeError("No series name found in the filenames; please provide --name")

    # A tie is ambiguous, so let the caller request an explicit --name.
    highest = max(names.values())
    winners = []
    # Collect every title tied for the highest occurrence count.
    for name, count in names.items():
        # Only the most frequent names are valid inference candidates.
        if count == highest:
            winners.append(name)
    # Reject an ambiguous tie instead of silently choosing one series.
    if len(winners) != 1:
        raise RuntimeError(
            "Multiple series names are equally common: %s; please provide --name"
            % ", ".join(winners)
        )
    return winners[0]


def episode_files(directory):
    """Find files in a directory whose names tvnamer can parse as episodes.

    tvnamer's FileFinder and FileParser handle the search and filename
    parsing. They use the Config values available in this helper process.
    The user configuration file (~/.config/tvnamer/tvnamer.json) is loaded
    later by the tvnamer process; custom filters and filename patterns from
    that file therefore do not affect this preliminary search.

    Args:
        directory: Directory to search.

    Returns:
        Absolute paths to files that tvnamer can parse as episodes.

    Raises:
        ImportError: If the tvnamer package is unavailable.
        OSError: If the directory cannot be read.
    """
    from tvnamer.config import Config
    from tvnamer.files import FileFinder, FileParser
    from tvnamer.tvnamer_exceptions import InvalidFilename

    # FileFinder applies tvnamer extension, blacklist, and recursion settings.
    found = FileFinder(
        directory,
        with_extension=Config["valid_extensions"],
        filename_blacklist=Config["filename_blacklist"],
        recursive=Config["recursive"],
    ).find_files()

    # Keep only paths that the episode parser can actually interpret.
    valid = []
    # Test each discovered file against tvnamer episode patterns.
    for path in found:
        try:
            FileParser(path).parse()
        except InvalidFilename:
            continue
        valid.append(path)
    return valid


def normalize_title(value):
    """Normalize a title so punctuation and letter case do not affect matching.

    Args:
        value: Title to normalize.

    Returns:
        The title in lowercase with only ASCII letters and digits.
    """
    # Apply the same punctuation-free form to filenames, titles, and aliases.
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def search_tvdb(name):
    """Search TheTVDB and return the selected numeric series ID.

    The website populates its search results with JavaScript, so its HTML page
    cannot be used to read the results directly. This function sends a request
    to the public web search endpoint used by the site. It checks both English
    titles and localized aliases. A unique exact title or alias match is
    selected automatically; otherwise, the user is shown a numbered list.

    Args:
        name: Series title or localized alias to search for.

    Returns:
        The numeric TheTVDB series ID.

    Raises:
        RuntimeError: If no series are found or the selection is cancelled.
        URLError: If TheTVDB cannot be reached.
        OSError: If the HTTP response cannot be read.
        ValueError: If the search response is not valid JSON.
    """
    # The Referer mirrors the search page URL used when a person searches in a browser.
    page_url = "https://thetvdb.com/search?" + urlencode({"query": name})
    # This is the JSON request shape used by TheTVDB website search frontend.
    payload = {"requests": [{"indexName": "TVDB", "params": {"query": name}}]}
    request = Request(
        "https://api4.thetvdb.com/web/search/queries",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Referer": page_url,
            "User-Agent": "tvnamer-series-id-lookup/1.0",
        },
    )
    # A timeout prevents an unresponsive site from hanging the command indefinitely.
    with urlopen(request, timeout=20) as response:
        data = json.loads(response.read().decode("utf-8"))

    # Flatten the search response into series-only candidates.
    results = []
    # Each response group contains a separate list of search hits.
    for group in data.get("results", []):
        # Ignore malformed groups instead of stopping the entire lookup.
        if not isinstance(group, dict):
            continue
        # Inspect the hits in this group one by one.
        for hit in group.get("hits", []):
            # A hit must be an object before its fields can be read.
            if not isinstance(hit, dict):
                continue
            # TVDB also indexes movies and people; keep series records only.
            object_id = str(hit.get("objectID", ""))
            # Skip records whose object identifier does not mark them as series.
            if not object_id.startswith("series-"):
                continue
            try:
                # Prefer the numeric id field; objectID is a fallback like "series-367506".
                series_id = int(hit.get("id") or object_id.split("-", 1)[1])
            except (TypeError, ValueError):
                continue
            results.append(
                (series_id, hit.get("name") or "", hit.get("aliases") or [])
            )

    # Remove duplicate series while preserving TheTVDB's relevance order.
    unique = {}
    # Preserve the first (highest-ranked) occurrence of each series ID.
    for series_id, title, aliases in results:
        unique.setdefault(series_id, (title, aliases))
    # No usable series hits means the query did not find a series.
    if not unique:
        raise RuntimeError("No series results found on TheTVDB")

    # Prefer a unique exact title/alias match over prompting for every search result.
    wanted = normalize_title(name)
    exact = []
    # Compare each unique series against its canonical title and aliases.
    for series_id, (title, aliases) in unique.items():
        # First check the canonical title returned by TheTVDB.
        title_matches = wanted == normalize_title(title)
        alias_matches = False
        # Then check localized and alternate titles if the canonical title differs.
        for alias in aliases:
            # Alias records must be strings before they can be normalized.
            if isinstance(alias, str):
                # Stop at the first matching alias for this series.
                if wanted == normalize_title(alias):
                    alias_matches = True
                    break
        # Keep a series once if either its title or any alias matched.
        if title_matches or alias_matches:
            exact.append(series_id)
    # Select automatically only when exactly one series matched by title or alias.
    if len(exact) == 1:
        return exact[0]

    # If no unique exact match exists, preserve result order for the user selection.
    candidates = list(unique.items())
    print("Matches for %r:" % name)
    # Number the remaining candidates so the user can choose the right series.
    for number, (series_id, (title, _aliases)) in enumerate(candidates, 1):
        print("  %d) %s (ID %d)" % (number, title or "Untitled", series_id))

    # Keep prompting until the user selects a listed result or cancels.
    while True:
        choice = input("Select the matching series (number, q to cancel): ").strip()
        # q is an explicit cancellation and should stop the whole lookup.
        if choice.lower() == "q":
            raise RuntimeError("Cancelled")
        # Accept only a numeric choice within the displayed list bounds.
        if choice.isdigit() and 1 <= int(choice) <= len(candidates):
            return candidates[int(choice) - 1][0]
        print("Please enter one of the listed numbers.")


def main():
    """Parse options, identify the series, and run tvnamer.

    This function coordinates the complete workflow: parse command-line
    options, find episode files, keep files matching one series, look up its
    TheTVDB ID, and invoke tvnamer. Without --batch, tvnamer keeps its
    per-file rename confirmation prompts.

    Returns:
        tvnamer's exit code, or 1 if preparation fails.
    """
    # RawDescriptionHelpFormatter preserves the usage examples in the module docstring.
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=".",
        help="Directory containing episodes (default: current directory)",
    )
    parser.add_argument(
        "--name",
        help="Series name; otherwise infer it from the filenames",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Ask tvnamer to preview changes without renaming files",
    )
    parser.add_argument(
        "--batch",
        action="store_true",
        help="Ask tvnamer to rename files without confirmation prompts",
    )
    args = parser.parse_args()

    # Resolve the input once so discovery and the child process use stable paths.
    directory = os.path.abspath(args.path)
    # argparse handles a bad directory as a command-line usage error.
    if not os.path.isdir(directory):
        parser.error("Not a directory: %s" % directory)

    try:
        # Sorting makes selection and processing order repeatable between runs.
        paths = sorted(episode_files(directory))
    except (ImportError, OSError, ValueError) as error:
        print("Could not read the tvnamer configuration: %s" % error, file=sys.stderr)
        return 1
    # Do not query TheTVDB if the directory contains no parseable episodes.
    if not paths:
        parser.error("No episode files found in %s" % directory)

    try:
        # An explicit name takes precedence; otherwise infer it from the most common filename title.
        name = args.name or infer_series(paths)
        from tvnamer.files import FileParser
        from tvnamer.tvnamer_exceptions import InvalidFilename

        # Do not let files from another series in the same folder receive this series ID.
        selected_paths = []
        wanted_name = normalize_title(name)
        # Keep only episodes whose parsed title belongs to the selected series.
        for path in paths:
            try:
                parsed_name = FileParser(path).parse().seriesname
            except InvalidFilename:
                continue
            # Handle filename patterns that contain episode numbers but no series title.
            if parsed_name is None:
                # A missing parsed title is accepted only when the user gave --name.
                if args.name:
                    # An explicit --name lets tvnamer identify these nameless episodes.
                    selected_paths.append(path)
            # Otherwise retain the file only if its parsed title matches the chosen title.
            elif normalize_title(parsed_name) == wanted_name:
                selected_paths.append(path)

        paths = selected_paths
        # Stop rather than passing an empty or unrelated file list to tvnamer.
        if not paths:
            raise RuntimeError("No episode files found for series %r" % name)

        print("Series name: %s" % name)
        series_id = search_tvdb(name)
    except (RuntimeError, URLError, OSError) as error:
        print("Error: %s" % error, file=sys.stderr)
        return 1

    # Use this Python interpreter and module entry point to run the checkout version of tvnamer.
    command = [sys.executable, "-m", "tvnamer", "--series-id=%d" % series_id]
    # Forward automation flags only when explicitly requested by the caller.
    # Batch mode is opt-in so normal runs keep tvnamer per-file prompts.
    if args.batch:
        command.append("--batch")
    # Dry-run mode is forwarded only when the caller requested it.
    if args.dry_run:
        command.append("--dry-run")
    command.extend(paths)

    print("TVDB ID %d; starting tvnamer." % series_id)
    # Return the child process exit status to the shell.
    return subprocess.call(command)


# Run the command-line workflow only when this file is executed directly.
if __name__ == "__main__":
    sys.exit(main())
