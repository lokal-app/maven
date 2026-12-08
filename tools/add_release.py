#!/usr/bin/env python3
"""Adds one release of a library to this Maven repository, after checking it.

    tools/add_release.py --repository <owner/name> --tag <tag> --archive <maven-repository.zip> --published <folder>

The archive is a Maven repository of that one release: group/artifact/version/files, each file with its signature
beside it (<file>.asc). The library's own workflow built it and attached it to its release on GitHub; the "Add a
release" workflow downloaded it. Nothing in it is trusted until it has passed every check here:

1. The repository is in publishers.json, and every file is under a group that repository may publish.
2. The archive holds one version, the one the tag names, and this repository doesn't have it yet.
3. Every file is signed by a key in keys/, and the signature is good.
4. Every checksum the archive carries matches its file.

Then the files are copied into the published folder, with checksums worked out here, and each library's list of
versions (maven-metadata.xml) is written again. Any check that fails stops it before anything is copied.

The published folder is a checkout of the `published` branch: what GitHub Pages serves. This file, publishers.json and
keys/ are on `main`, where a change needs a pull request.

Needs Python 3.9 or later and gpg. No other packages.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent

# The kinds of checksum a release may bring, each of which is checked.
CHECKSUMS = {"md5": hashlib.md5, "sha1": hashlib.sha1, "sha256": hashlib.sha256, "sha512": hashlib.sha512}
# The kinds written beside what's published. sha1 is the one Gradle asks for, to see whether a file it has is this
# one; sha512 is for checking a file by hand. Nothing reads the others, or any checksum of a signature.
WRITTEN = ("sha1", "sha512")
SIGNATURE = ".asc"
METADATA = "maven-metadata.xml"

# GitHub Pages serves no file over 100 MB, and a release this large is a mistake long before that.
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_RELEASE_BYTES = 500 * 1024 * 1024
MAX_FILES = 20_000

# A path part: a group's segment, an artifact, a version or a file name. No slashes, no "..", nothing a shell or a
# URL would read specially.
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


class Refused(Exception):
    """The release isn't added, for the reason given."""


@dataclass(frozen=True)
class Entry:
    """One file of the release: where it goes, and what it belongs to."""

    path: PurePosixPath
    group: str
    artifact: str
    version: str

    @property
    def name(self) -> str:
        return self.path.name


def checksum_kind(name: str) -> str | None:
    """The kind of checksum a file is ("sha1" for x.jar.sha1), or None when it isn't one."""
    suffix = name.rsplit(".", 1)[-1] if "." in name else ""
    return suffix if suffix in CHECKSUMS else None


def is_signature(name: str) -> bool:
    return name.endswith(SIGNATURE)


def entry_for(path: str) -> Entry:
    """Reads an archive path as group/artifact/version/file, or refuses it."""
    if path.startswith("/") or "\\" in path:
        raise Refused(f"{path!r} isn't a path inside a Maven repository.")
    parts = PurePosixPath(path).parts
    if len(parts) < 4:
        raise Refused(f"{path!r} isn't group/artifact/version/file.")
    for part in parts:
        if not NAME.match(part) or part in (".", ".."):
            raise Refused(f"{path!r} has a part, {part!r}, that isn't a plain name.")
    *group, artifact, version, name = parts
    if not name.startswith(f"{artifact}-{version}"):
        raise Refused(f"{path!r}: a file of {artifact} {version} must be named {artifact}-{version}…")
    return Entry(PurePosixPath(*parts), ".".join(group), artifact, version)


def read_archive(archive: Path, into: Path) -> list[Entry]:
    """Unpacks the archive into a scratch folder, refusing anything that isn't an ordinary file of a release."""
    entries: list[Entry] = []
    total = 0
    try:
        opened = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as e:
        raise Refused(f"The archive isn't a zip file: {e}.") from e
    with opened as zipped:
        infos = [info for info in zipped.infolist() if not info.is_dir()]
        if not infos:
            raise Refused("The archive is empty.")
        if len(infos) > MAX_FILES:
            raise Refused(f"The archive has {len(infos)} files; the most allowed is {MAX_FILES}.")
        seen = set()
        for info in infos:
            # The file type is in the top bits of the mode. A symbolic link could point outside the repository.
            kind = (info.external_attr >> 16) & 0o170000
            if kind not in (0, 0o100000):
                raise Refused(f"{info.filename!r} isn't an ordinary file.")
            if PurePosixPath(info.filename).name.startswith(METADATA):
                continue  # The version list of one release. This repository writes its own.
            entry = entry_for(info.filename)
            if entry.path in seen:
                raise Refused(f"{info.filename!r} is in the archive twice.")
            seen.add(entry.path)
            if info.file_size > MAX_FILE_BYTES:
                raise Refused(f"{info.filename!r} is {info.file_size} bytes; the most allowed is {MAX_FILE_BYTES}.")
            target = into / entry.path
            target.parent.mkdir(parents=True, exist_ok=True)
            with zipped.open(info) as source, open(target, "wb") as out:
                # Both limits count what really comes out of the archive, not what it says its sizes are.
                written = 0
                while chunk := source.read(1024 * 1024):
                    written += len(chunk)
                    total += len(chunk)
                    if written > MAX_FILE_BYTES:
                        raise Refused(f"{info.filename!r} unpacks to more than {MAX_FILE_BYTES} bytes.")
                    if total > MAX_RELEASE_BYTES:
                        raise Refused(f"The release unpacks to more than {MAX_RELEASE_BYTES} bytes.")
                    out.write(chunk)
            entries.append(entry)
    if not entries:
        raise Refused("The archive has no files of a release.")
    return entries


def allowed_groups(publishers: dict, repository: str) -> list[str]:
    groups = publishers.get(repository)
    if not groups:
        raise Refused(f"{repository} isn't in publishers.json, so it can't publish here.")
    return groups


def check_groups(entries: list[Entry], groups: list[str], repository: str) -> None:
    """A library publishes under its own groups only: Calling can't publish something named as Core."""
    for entry in entries:
        if not any(entry.group == group or entry.group.startswith(group + ".") for group in groups):
            raise Refused(f"{entry.path}: {repository} may publish under {', '.join(groups)}, not {entry.group}.")


def check_version(entries: list[Entry], tag: str) -> str:
    versions = sorted({entry.version for entry in entries})
    if len(versions) != 1:
        raise Refused(f"A release is one version; the archive has {', '.join(versions)}.")
    version = versions[0]
    if "SNAPSHOT" in version.upper():
        raise Refused(f"{version} is a snapshot. This repository keeps releases, which never change.")
    # core-v1.2.3, v1.2.3 and 1.2.3 all name 1.2.3.
    if not (tag == version or tag.endswith("v" + version)):
        raise Refused(f"Tag {tag} doesn't name version {version}.")
    return version


def check_new(entries: list[Entry], repository_root: Path) -> None:
    """A published version never changes, so one that is here already is refused whole."""
    for folder in sorted({entry.path.parent for entry in entries}):
        if (repository_root / folder).exists():
            raise Refused(f"{folder} is published already. A version can't be published twice; release a new one.")


def check_checksums(entries: list[Entry], unpacked: Path) -> None:
    names = {entry.path for entry in entries}
    for entry in entries:
        kind = checksum_kind(entry.name)
        if kind is None:
            continue
        subject = entry.path.with_name(entry.name[: -len(kind) - 1])
        if subject not in names:
            raise Refused(f"{entry.path} is the checksum of a file that isn't in the archive.")
        expected = (unpacked / entry.path).read_text(errors="replace").split()
        actual = digest(unpacked / subject, kind)
        if not expected or expected[0].lower() != actual:
            raise Refused(f"{entry.path} doesn't match {subject.name}: the file was changed or damaged.")


def digest(file: Path, kind: str) -> str:
    hasher = CHECKSUMS[kind]()
    with open(file, "rb") as f:
        while chunk := f.read(1024 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest()


def trusted_keyring(keys: Path, home: Path) -> set[str]:
    """Imports keys/*.asc into a keyring of its own and returns their fingerprints, primary keys and subkeys."""
    files = sorted(keys.glob("*.asc"))
    if not files:
        raise Refused(f"No public keys in {keys}, so no signature can be checked.")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    for file in files:
        run_gpg(home, "--import", str(file))
    listing = run_gpg(home, "--list-keys", "--with-colons", "--with-subkey-fingerprints").stdout
    fingerprints = {line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:")}
    if not fingerprints:
        raise Refused(f"The files in {keys} hold no public key.")
    return fingerprints


def run_gpg(home: Path, *arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", "--no-tty", "--status-fd", "1", *arguments],
        capture_output=True, text=True, check=False,
    )


def check_signatures(entries: list[Entry], unpacked: Path, home: Path, trusted: set[str]) -> None:
    """Every file but checksums and signatures themselves is signed, by one of the trusted keys."""
    names = {entry.path for entry in entries}
    for entry in entries:
        if checksum_kind(entry.name):
            continue
        if is_signature(entry.name):
            signed = entry.name[: -len(SIGNATURE)]
            if entry.path.with_name(signed) not in names:
                raise Refused(f"{entry.path} is the signature of a file that isn't in the archive.")
            # A checksum isn't checked by a signature, and isn't kept: its signature would be left with nothing
            # beside it, and what's published would no longer pass its own check.
            if checksum_kind(signed):
                raise Refused(f"{entry.path} is the signature of a checksum. Checksums aren't signed.")
            continue
        signature = entry.path.with_name(entry.name + SIGNATURE)
        if signature not in names:
            raise Refused(f"{entry.path} isn't signed: there's no {signature.name}.")
        status = run_gpg(home, "--verify", str(unpacked / signature), str(unpacked / entry.path)).stdout
        # VALIDSIG's third field is the fingerprint of the key that signed; its last is the primary key's.
        valid = [line.split() for line in status.splitlines() if line.startswith("[GNUPG:] VALIDSIG ")]
        good = any(line.startswith("[GNUPG:] GOODSIG ") for line in status.splitlines())
        if not good or not valid or valid[0][2] not in trusted:
            raise Refused(f"{entry.path}: the signature isn't a good one from a key in keys/.")


def version_key(version: str):
    """Orders versions as releases go: 1.0.0-rc.1 < 1.0.0-rc.2 < 1.0.0 < 1.0.1 < 1.10.0."""
    match = re.match(r"^(\d+(?:\.\d+)*)(?:[-.]?(.+))?$", version)
    if not match:
        return ((), 0, ((1, version),))
    numbers = tuple(int(n) for n in match.group(1).split("."))
    qualifier = match.group(2)
    if qualifier is None:
        return (numbers, 1, ())
    parts = tuple((0, int(p)) if p.isdigit() else (1, p.lower()) for p in re.split(r"[.-]", qualifier))
    return (numbers, 0, parts)


def write_checksums(file: Path) -> None:
    for kind in WRITTEN:
        file.with_name(f"{file.name}.{kind}").write_text(digest(file, kind))


def published_versions(artifact_folder: Path, artifact: str) -> list[str]:
    """
    An artifact's versions, oldest first, from the version folders that are there. Two that order the same, as
    1.0.0-rc.1 and 1.0.0-rc-1 do, go by their names: the order never depends on how the folder happens to be listed.
    """
    return sorted(
        (child.name for child in artifact_folder.iterdir() if child.is_dir() and any(child.glob(f"{artifact}-{child.name}*"))),
        key=lambda version: (version_key(version), version),
    )


def metadata_text(group: str, artifact: str, versions: list[str], updated: str) -> str:
    """
    An artifact's list of versions, as maven-metadata.xml has it. `updated` is the time as yyyyMMddHHmmss.

    check_published.py expects every list on the published branch to be exactly this text. A change here has to come
    with every list there written again, or nothing more is put online.
    """
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<metadata>",
        f"  <groupId>{group}</groupId>",
        f"  <artifactId>{artifact}</artifactId>",
        "  <versioning>",
        f"    <latest>{versions[-1]}</latest>",
        f"    <release>{versions[-1]}</release>",
        "    <versions>",
        *[f"      <version>{version}</version>" for version in versions],
        "    </versions>",
        f"    <lastUpdated>{updated}</lastUpdated>",
        "  </versioning>",
        "</metadata>",
        "",
    ]
    return "\n".join(lines)


def write_metadata(artifact_folder: Path, group: str, artifact: str, now: datetime) -> None:
    """The list of an artifact's versions (maven-metadata.xml), with its checksums."""
    versions = published_versions(artifact_folder, artifact)
    if not versions:
        return
    metadata = artifact_folder / METADATA
    metadata.write_text(metadata_text(group, artifact, versions, now.strftime("%Y%m%d%H%M%S")))
    write_checksums(metadata)
    # A list written when more kinds were kept has those beside it still, and they'd now be of the list as it was.
    for kind in CHECKSUMS:
        if kind not in WRITTEN:
            metadata.with_name(f"{METADATA}.{kind}").unlink(missing_ok=True)


def copy_in(entries: list[Entry], unpacked: Path, repository_root: Path, now: datetime) -> None:
    artifacts = set()
    for entry in entries:
        if checksum_kind(entry.name):
            continue  # Checked above; the ones kept are worked out here, from the file that was checked.
        target = repository_root / entry.path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(unpacked / entry.path, target)
        if not is_signature(entry.name):
            write_checksums(target)
        artifacts.add((entry.path.parent.parent, entry.group, entry.artifact))
    for folder, group, artifact in sorted(artifacts):
        write_metadata(repository_root / folder, group, artifact, now)


def add_release(repository: str, tag: str, archive: Path, published: Path, root: Path = ROOT, now: datetime | None = None) -> str:
    """
    Checks the release and adds it to `published`. Returns a line saying what was added. Raises Refused, with nothing
    changed. `root` holds publishers.json and keys/.
    """
    publishers = json.loads((root / "publishers.json").read_text())
    groups = allowed_groups(publishers, repository)
    repository_root = published
    with tempfile.TemporaryDirectory() as scratch:
        unpacked = Path(scratch) / "release"
        home = Path(scratch) / "gnupg"
        entries = read_archive(archive, unpacked)
        check_groups(entries, groups, repository)
        version = check_version(entries, tag)
        check_new(entries, repository_root)
        check_checksums(entries, unpacked)
        trusted = trusted_keyring(root / "keys", home)
        check_signatures(entries, unpacked, home, trusted)
        copy_in(entries, unpacked, repository_root, now or datetime.now(timezone.utc))
        subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], capture_output=True, check=False)
    artifacts = sorted({f"{entry.group}:{entry.artifact}" for entry in entries})
    return f"Added {version} of {len(artifacts)} artifacts from {repository} ({tag})."


def main() -> int:
    parser = argparse.ArgumentParser(description="Adds one release of a library to this Maven repository, after checking it.")
    parser.add_argument("--repository", required=True, help="the library's GitHub repository, as owner/name")
    parser.add_argument("--tag", required=True, help="the tag of the release")
    parser.add_argument("--archive", required=True, type=Path, help="the release's maven-repository.zip")
    parser.add_argument("--published", required=True, type=Path, help="a checkout of the published branch, to add the release to")
    arguments = parser.parse_args()
    if not arguments.published.is_dir():
        parser.error(f"{arguments.published} isn't a folder")
    try:
        print(add_release(arguments.repository, arguments.tag, arguments.archive, arguments.published))
    except Refused as refused:
        print(f"::error::Not added: {refused}")
        print(f"Not added: {refused}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
