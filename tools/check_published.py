#!/usr/bin/env python3
"""Checks everything on the published branch before it's put online.

    tools/check_published.py --published <folder>

add_release.py checks a release before adding it. This checks what's there, whichever way it got there: a file pushed
to the published branch without passing those checks is found here, and the "Deploy" workflow, which runs from main
only, then puts nothing online.

For every file of a library:
- it's at group/artifact/version/file, under a group publishers.json lists;
- it's signed by a key in keys/, and the signature is good;
- every checksum beside it matches.

A library's list of versions (maven-metadata.xml) is written here, not signed by the library. It's checked another way:
it must be, to the letter, the list add_release.py writes for the versions that are there. Only its time may differ.

Nothing else may be on the branch but index.html and .nojekyll, which aren't read: "Deploy" puts main's landing page
(site/index.html) online, not the branch's.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import add_release
from add_release import METADATA, ROOT, Refused

# What the branch has besides libraries. Neither is put online: "Deploy" replaces the first and removes the second.
OTHER_FILES = {"index.html", ".nojekyll"}


def check_published(published: Path, root: Path = ROOT) -> str:
    """Checks every file under `published`. Returns a line saying what was checked. Raises Refused at the first fault."""
    publishers = json.loads((root / "publishers.json").read_text())
    groups = sorted({group for listed in publishers.values() for group in listed})

    entries, metadata = [], []
    for file in sorted(published.rglob("*")):
        relative = file.relative_to(published)
        if relative.parts[0] == ".git":
            continue
        if file.is_symlink():
            raise Refused(f"{relative} is a symbolic link.")
        if file.is_dir():
            continue
        path = relative.as_posix()
        if path in OTHER_FILES:
            continue
        if file.name.startswith(METADATA):
            metadata.append(relative)
            continue
        entry = add_release.entry_for(path)
        if not any(entry.group == group or entry.group.startswith(group + ".") for group in groups):
            raise Refused(f"{path} is under {entry.group}, which nobody in publishers.json may publish.")
        entries.append(entry)

    add_release.check_checksums(entries, published)
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch) / "gnupg"
        trusted = add_release.trusted_keyring(root / "keys", home)
        try:
            add_release.check_signatures(entries, published, home, trusted)
        finally:
            subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], capture_output=True, check=False)

    artifacts = {entry.path.parent.parent: entry for entry in entries}
    for folder, entry in sorted(artifacts.items()):
        listing = published / folder / METADATA
        if not listing.is_file():
            raise Refused(f"{folder} has no {METADATA}.")
        # Compared as text, not parsed: a list that reads differently to Maven than to this check, with a version in
        # a comment for one, isn't the same text.
        written = listing.read_bytes()
        updated = re.search(rb"<lastUpdated>([0-9]{14})</lastUpdated>", written)
        there = add_release.published_versions(published / folder, entry.artifact)
        expected = add_release.metadata_text(entry.group, entry.artifact, there, updated.group(1).decode() if updated else "")
        if written != expected.encode():
            raise Refused(f"{folder / METADATA} isn't the list of the versions there ({', '.join(there)}) as add_release.py writes it.")
    for relative in metadata:
        if relative.parent not in artifacts:
            raise Refused(f"{relative} isn't in a library's folder.")
        if relative.name == METADATA:
            continue
        kind = add_release.checksum_kind(relative.name)
        if kind is None or relative.name != f"{METADATA}.{kind}":
            raise Refused(f"{relative} isn't a version list or its checksum.")
        if (published / relative).read_text(errors="replace").split()[:1] != [add_release.digest(published / relative.parent / METADATA, kind)]:
            raise Refused(f"{relative} doesn't match {METADATA}.")

    signed = sum(1 for entry in entries if add_release.is_signature(entry.name))
    return f"Checked {signed} signed files of {len(artifacts)} artifacts: all Lokal's, all as they were signed."


def main() -> int:
    parser = argparse.ArgumentParser(description="Checks everything on the published branch before it's put online.")
    parser.add_argument("--published", required=True, type=Path, help="a checkout of the published branch")
    arguments = parser.parse_args()
    if not arguments.published.is_dir():
        parser.error(f"{arguments.published} isn't a folder")
    try:
        print(check_published(arguments.published))
    except Refused as refused:
        print(f"::error::Not put online: {refused}")
        print(f"Not put online: {refused}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
