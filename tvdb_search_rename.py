#!/usr/bin/env python3
"""Find a series ID on TheTVDB's public website and pass files to tvnamer."""

import argparse
import json
from collections import Counter
import os
import re
import subprocess
import sys
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def infer_series(paths):
    # Use tvnamer's own filename patterns so the inferred name matches what it
    # would send to TheTVDB (for example, "Example.Show.S01E01.mkv").
    try:
        from tvnamer.files import FileParser
        from tvnamer.tvnamer_exceptions import InvalidFilename
    except ImportError as error:
        raise RuntimeError("Run this script with tvnamer's Python environment") from error

    names = Counter()
    for path in paths:
        try:
            name = FileParser(path).parse().seriesname
        except (InvalidFilename, ValueError, OSError):
            continue
        if name:
            names[name] += 1
    if not names:
        raise RuntimeError("Kein Serienname in den Dateinamen gefunden; bitte --name angeben")
    highest = max(names.values())
    winners = [name for name, count in names.items() if count == highest]
    if len(winners) != 1:
        raise RuntimeError("Mehrere Seriennamen erkannt: %s; bitte --name angeben" % ", ".join(winners))
    return winners[0]


def episode_files(directory):
    from tvnamer.config import Config
    from tvnamer.files import FileFinder, FileParser
    from tvnamer.tvnamer_exceptions import InvalidFilename

    found = FileFinder(
        directory,
        with_extension=Config["valid_extensions"],
        filename_blacklist=Config["filename_blacklist"],
        recursive=Config["recursive"],
    ).find_files()
    valid = []
    for path in found:
        try:
            FileParser(path).parse()
        except InvalidFilename:
            continue
        valid.append(path)
    return valid


def normalize_title(value):
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def search_tvdb(name):
    # The website renders its results with this public endpoint; the plain
    # /search HTML contains only an empty JavaScript result container.
    page_url = "https://thetvdb.com/search?" + urlencode({"query": name})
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
    with urlopen(request, timeout=20) as response:
        data = json.loads(response.read().decode("utf-8"))

    results = []
    for group in data.get("results", []):
        if not isinstance(group, dict):
            continue
        for hit in group.get("hits", []):
            if not isinstance(hit, dict):
                continue
            object_id = str(hit.get("objectID", ""))
            if not object_id.startswith("series-"):
                continue
            try:
                series_id = int(hit.get("id") or object_id.split("-", 1)[1])
            except (TypeError, ValueError):
                continue
            results.append((series_id, hit.get("name") or "", hit.get("aliases") or []))

    # Keep one result per series while preserving TVDB's relevance order.
    unique = {}
    for series_id, title, aliases in results:
        unique.setdefault(series_id, (title, aliases))
    if not unique:
        raise RuntimeError("Keine Serienergebnisse auf TheTVDB gefunden")

    wanted = normalize_title(name)
    exact = [
        series_id for series_id, (title, aliases) in unique.items()
        if wanted == normalize_title(title)
        or any(wanted == normalize_title(alias) for alias in aliases if isinstance(alias, str))
    ]
    if len(exact) == 1:
        return exact[0]

    candidates = list(unique.items())
    print("Treffer für %r:" % name)
    for number, (series_id, (title, _aliases)) in enumerate(candidates, 1):
        print("  %d) %s (ID %d)" % (number, title or "Ohne Titel", series_id))
    while True:
        choice = input("Passende Serie auswählen (Nummer, q zum Abbrechen): ").strip()
        if choice.lower() == "q":
            raise RuntimeError("Abgebrochen")
        if choice.isdigit() and 1 <= int(choice) <= len(candidates):
            return candidates[int(choice) - 1][0]
        print("Bitte eine angezeigte Nummer eingeben.")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", default=".", help="Ordner mit Episoden (Standard: aktueller Ordner)")
    parser.add_argument("--name", help="Serienname; sonst aus den Dateinamen ermittelt")
    parser.add_argument("--dry-run", action="store_true", help="tvnamer zeigt Änderungen nur an")
    parser.add_argument("--batch", action="store_true", help="tvnamer benennt ohne Rückfragen um")
    args = parser.parse_args()

    directory = os.path.abspath(args.path)
    if not os.path.isdir(directory):
        parser.error("kein Verzeichnis: %s" % directory)
    try:
        paths = sorted(episode_files(directory))
    except (ImportError, OSError, ValueError) as error:
        print("Fehler beim Einlesen der tvnamer-Konfiguration: %s" % error, file=sys.stderr)
        return 1
    if not paths:
        parser.error("keine Dateien in %s" % directory)
    try:
        name = args.name or infer_series(paths)
        from tvnamer.files import FileParser
        from tvnamer.tvnamer_exceptions import InvalidFilename

        selected_paths = []
        wanted_name = normalize_title(name)
        for path in paths:
            try:
                parsed_name = FileParser(path).parse().seriesname
            except InvalidFilename:
                continue
            if parsed_name is None:
                if args.name:
                    selected_paths.append(path)
            elif normalize_title(parsed_name) == wanted_name:
                selected_paths.append(path)
        paths = selected_paths
        if not paths:
            raise RuntimeError("Keine Episodendateien für die Serie %r gefunden" % name)

        print("Serienname: %s" % name)
        series_id = search_tvdb(name)
    except (RuntimeError, URLError, OSError) as error:
        print("Fehler: %s" % error, file=sys.stderr)
        return 1

    command = [sys.executable, "-m", "tvnamer", "--series-id=%d" % series_id]
    if args.batch:
        command.append("--batch")
    if args.dry_run:
        command.append("--dry-run")
    command.extend(paths)
    print("TVDB-ID %d; starte tvnamer." % series_id)
    return subprocess.call(command)


if __name__ == "__main__":
    sys.exit(main())
