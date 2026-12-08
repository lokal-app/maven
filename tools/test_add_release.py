"""Tests of add_release.py, with releases made here and signed by keys made here.

    python3 -m unittest discover -s tools -v
"""
import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import add_release
import check_published
from add_release import Refused

CORE = "lokal-app/lokal-core-mobile"
CALLING = "lokal-app/lokal-calling-mobile"
NOW = datetime(2026, 12, 7, 10, 30, 0, tzinfo=timezone.utc)


def gpg(home: Path, *arguments: str) -> str:
    done = subprocess.run(["gpg", "--homedir", str(home), "--batch", "--no-tty", "--pinentry-mode", "loopback",
                           "--passphrase", "", *arguments], capture_output=True, text=True)
    if done.returncode != 0:
        raise AssertionError(done.stderr)
    return done.stdout


class ReleaseTestCase(unittest.TestCase):
    """Keys, a repository to publish into, and releases to publish. Its subclasses have the tests."""

    @classmethod
    def setUpClass(cls):
        # A short path: gpg's agent listens on a socket in its home, and a socket's path has a small limit.
        cls.scratch = Path(tempfile.mkdtemp(prefix="mvn"))
        cls.lokal = cls.make_key("lokal", "Lokal Test <lokal@example.invalid>")
        cls.stranger = cls.make_key("stranger", "Stranger <stranger@example.invalid>")

    @classmethod
    def tearDownClass(cls):
        for home in (cls.lokal, cls.stranger):
            subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], capture_output=True)
        shutil.rmtree(cls.scratch, ignore_errors=True)

    @classmethod
    def make_key(cls, name: str, user: str) -> Path:
        home = cls.scratch / name
        home.mkdir(mode=0o700)
        gpg(home, "--quick-generate-key", user, "ed25519", "sign", "never")
        return home

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="repo", dir=self.scratch))
        self.published_folder = Path(tempfile.mkdtemp(prefix="pub", dir=self.scratch))
        (self.root / "keys").mkdir()
        (self.root / "keys" / "lokal.asc").write_text(gpg(self.lokal, "--armor", "--export"))
        (self.root / "publishers.json").write_text(json.dumps({
            CORE: ["com.lokalapps.sdk.core"],
            CALLING: ["com.lokalapps.sdk.calling"],
        }))

    # --- Making releases ---------------------------------------------------------------------------------------------

    def release(self, files: dict, signer: Path = None, unsigned=(), checksums=True, extra: dict = None) -> Path:
        """A zip of `files` (path -> bytes), each signed and with checksums as Gradle writes them."""
        signer = signer or self.lokal
        folder = Path(tempfile.mkdtemp(prefix="rel", dir=self.scratch))
        written = {}
        for path, content in files.items():
            file = folder / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)
            written[path] = content
            if path not in unsigned:
                gpg(signer, "--armor", "--detach-sign", "--output", str(file) + ".asc", str(file))
                written[path + ".asc"] = Path(str(file) + ".asc").read_bytes()
        if checksums:
            for path, content in list(written.items()):
                written[path + ".sha1"] = hashlib.sha1(content).hexdigest().encode()
                written[path + ".sha256"] = hashlib.sha256(content).hexdigest().encode()
        written.update(extra or {})
        archive = folder / "maven-repository.zip"
        with zipfile.ZipFile(archive, "w") as zipped:
            for path, content in written.items():
                zipped.writestr(path, content)
        return archive

    @staticmethod
    def core(version: str, artifact: str = "core-runtime", group: str = "com/lokalapps/sdk/core") -> dict:
        base = f"{group}/{artifact}/{version}/{artifact}-{version}"
        return {f"{base}.jar": f"jar of {artifact} {version}".encode(), f"{base}.pom": f"<project>{artifact} {version}</project>".encode()}

    def add(self, archive: Path, repository: str = CORE, tag: str = None, version: str = "1.0.0") -> str:
        return add_release.add_release(repository, tag or f"core-v{version}", archive, self.published_folder, root=self.root, now=NOW)

    def published(self) -> list:
        root = self.published_folder
        return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())

    def refused(self, pattern: str, *arguments, **named):
        before = self.published()
        with self.assertRaisesRegex(Refused, pattern):
            self.add(*arguments, **named)
        self.assertEqual(before, self.published(), "a refused release must leave the repository as it was")



class AddReleaseTest(ReleaseTestCase):
    # --- A release that is added -------------------------------------------------------------------------------------

    def test_a_signed_release_is_added_with_checksums_and_a_version_list(self):
        message = self.add(self.release(self.core("1.0.0")))
        self.assertIn("Added 1.0.0 of 1 artifacts", message)
        folder = self.published_folder / "com/lokalapps/sdk/core/core-runtime"
        jar = folder / "1.0.0/core-runtime-1.0.0.jar"
        self.assertEqual(b"jar of core-runtime 1.0.0", jar.read_bytes())
        self.assertTrue((folder / "1.0.0/core-runtime-1.0.0.jar.asc").is_file())
        for kind in ("sha1", "sha512"):
            written = (folder / f"1.0.0/core-runtime-1.0.0.jar.{kind}").read_text()
            self.assertEqual(add_release.CHECKSUMS[kind](jar.read_bytes()).hexdigest(), written)
        metadata = (folder / "maven-metadata.xml").read_text()
        self.assertIn("<groupId>com.lokalapps.sdk.core</groupId>", metadata)
        self.assertIn("<artifactId>core-runtime</artifactId>", metadata)
        self.assertIn("<release>1.0.0</release>", metadata)
        self.assertIn("<lastUpdated>20261207103000</lastUpdated>", metadata)
        self.assertEqual(hashlib.sha1(metadata.encode()).hexdigest(), (folder / "maven-metadata.xml.sha1").read_text())

    def test_only_the_checksums_that_are_read_are_written_and_none_of_a_signature(self):
        # The release brings every kind, of every file and every signature; what's kept is worked out here.
        files = self.core("1.0.0")
        archive = self.release(files)  # With .sha1 and .sha256 of each file and each signature.
        with zipfile.ZipFile(archive, "a") as zipped:
            for path, content in files.items():
                signature = zipped.read(path + ".asc")
                zipped.writestr(path + ".md5", hashlib.md5(content).hexdigest())
                zipped.writestr(path + ".sha512", hashlib.sha512(content).hexdigest())
                zipped.writestr(path + ".asc.md5", hashlib.md5(signature).hexdigest())
                zipped.writestr(path + ".asc.sha512", hashlib.sha512(signature).hexdigest())
            brought = zipped.namelist()
        jar = "com/lokalapps/sdk/core/core-runtime/1.0.0/core-runtime-1.0.0.jar"
        for kind in add_release.CHECKSUMS:
            self.assertIn(f"{jar}.{kind}", brought)
            self.assertIn(f"{jar}.asc.{kind}", brought)
        self.add(archive)
        kinds = lambda start: sorted(name[len(start):] for name in self.published() if name.startswith(start))
        version = "com/lokalapps/sdk/core/core-runtime/1.0.0/core-runtime-1.0.0"
        self.assertEqual(["", ".asc", ".sha1", ".sha512"], kinds(version + ".jar"))
        self.assertEqual(["", ".asc", ".sha1", ".sha512"], kinds(version + ".pom"))
        self.assertEqual(["", ".sha1", ".sha512"], kinds("com/lokalapps/sdk/core/core-runtime/maven-metadata.xml"))

    def test_a_version_list_written_when_more_kinds_were_kept_loses_the_others(self):
        self.add(self.release(self.core("1.0.0")))
        listing = self.published_folder / "com/lokalapps/sdk/core/core-runtime/maven-metadata.xml"
        for kind in ("md5", "sha256"):
            listing.with_name(f"maven-metadata.xml.{kind}").write_text(add_release.digest(listing, kind))
        self.add(self.release(self.core("1.1.0")), version="1.1.0")
        beside = sorted(file.name for file in listing.parent.iterdir() if file.is_file())
        self.assertEqual(["maven-metadata.xml", "maven-metadata.xml.sha1", "maven-metadata.xml.sha512"], beside)
        # What an earlier release has beside its files stays as it was published.
        self.assertIn("of 1 artifacts", check_published.check_published(self.published_folder, root=self.root))

    def test_later_releases_join_the_version_list_in_release_order(self):
        for version in ("1.0.0-rc.1", "1.0.0", "1.0.0-rc.2", "1.10.0", "1.2.0"):
            self.add(self.release(self.core(version)), version=version)
        metadata = (self.published_folder / "com/lokalapps/sdk/core/core-runtime/maven-metadata.xml").read_text()
        versions = [line.strip()[9:-10] for line in metadata.splitlines() if line.strip().startswith("<version>")]
        self.assertEqual(["1.0.0-rc.1", "1.0.0-rc.2", "1.0.0", "1.2.0", "1.10.0"], versions)
        self.assertIn("<latest>1.10.0</latest>", metadata)

    def test_a_plugin_marker_under_a_sub_group_is_the_librarys_own(self):
        marker = self.core("1.0.0", "com.lokalapps.sdk.core.producer.gradle.plugin", "com/lokalapps/sdk/core/producer")
        self.add(self.release({**self.core("1.0.0"), **marker}))
        self.assertTrue((self.published_folder / "com/lokalapps/sdk/core/producer/com.lokalapps.sdk.core.producer.gradle.plugin/maven-metadata.xml").is_file())

    def test_the_archives_own_version_list_is_left_out(self):
        extra = {"com/lokalapps/sdk/core/core-runtime/maven-metadata.xml": b"<metadata>only this one</metadata>"}
        self.add(self.release(self.core("1.0.0"), extra=extra))
        self.assertNotIn("only this one", (self.published_folder / "com/lokalapps/sdk/core/core-runtime/maven-metadata.xml").read_text())

    def test_a_release_without_checksums_is_added_and_gets_them(self):
        self.add(self.release(self.core("1.0.0"), checksums=False))
        self.assertIn("com/lokalapps/sdk/core/core-runtime/1.0.0/core-runtime-1.0.0.pom.sha512", self.published())

    def test_other_forms_of_tag_name_the_same_version(self):
        self.add(self.release(self.core("1.0.0")), tag="v1.0.0")
        self.add(self.release(self.core("1.0.1")), tag="1.0.1")

    # --- Who may publish what ----------------------------------------------------------------------------------------

    def test_a_repository_that_is_not_approved_is_refused(self):
        self.refused("isn't in publishers.json", self.release(self.core("1.0.0")), repository="someone/else")

    def test_a_library_cannot_publish_under_anothers_group(self):
        self.refused("may publish under com.lokalapps.sdk.calling", self.release(self.core("1.0.0")), repository=CALLING)

    def test_a_group_that_only_starts_like_the_librarys_is_not_its_own(self):
        files = self.core("1.0.0", group="com/lokalapps/sdk/corextra")
        self.refused("not com.lokalapps.sdk.corextra", self.release(files))

    # --- Versions ----------------------------------------------------------------------------------------------------

    def test_a_version_that_is_published_cannot_be_published_again(self):
        self.add(self.release(self.core("1.0.0")))
        self.refused("is published already", self.release({**self.core("1.0.0"), **self.core("1.0.0", "core-settings")}))

    def test_one_release_is_one_version(self):
        self.refused("one version", self.release({**self.core("1.0.0"), **self.core("1.0.1", "core-settings")}))

    def test_the_tag_must_name_the_version(self):
        self.refused("doesn't name version 1.0.0", self.release(self.core("1.0.0")), tag="core-v1.0.1")
        self.refused("doesn't name version 1.0.0", self.release(self.core("1.0.0")), tag="core-v11.0.0")

    def test_a_snapshot_is_refused(self):
        self.refused("snapshot", self.release(self.core("1.0.0-SNAPSHOT")), version="1.0.0-SNAPSHOT")

    # --- Signatures and checksums ------------------------------------------------------------------------------------

    def test_an_unsigned_file_is_refused(self):
        files = self.core("1.0.0")
        self.refused("isn't signed", self.release(files, unsigned=[next(iter(files))]))

    def test_a_file_signed_by_a_key_that_is_not_lokals_is_refused(self):
        self.refused("isn't a good one from a key in keys/", self.release(self.core("1.0.0"), signer=self.stranger))

    def test_a_file_changed_after_it_was_signed_is_refused(self):
        archive = self.release(self.core("1.0.0"), checksums=False)
        changed = archive.with_name("changed.zip")
        with zipfile.ZipFile(archive) as source, zipfile.ZipFile(changed, "w") as out:
            for info in source.infolist():
                content = source.read(info)
                out.writestr(info.filename, b"something else" if info.filename.endswith(".jar") else content)
        self.refused("isn't a good one", changed)

    def test_a_checksum_that_does_not_match_is_refused(self):
        path = "com/lokalapps/sdk/core/core-runtime/1.0.0/core-runtime-1.0.0.jar.md5"
        self.refused("doesn't match core-runtime-1.0.0.jar", self.release(self.core("1.0.0"), extra={path: b"0" * 32}))

    def test_a_signature_of_a_checksum_is_refused(self):
        # Its checksum isn't kept, so the signature would be published with nothing beside it.
        jar = "com/lokalapps/sdk/core/core-runtime/1.0.0/core-runtime-1.0.0.jar"
        for kind in add_release.CHECKSUMS:
            with self.subTest(kind):
                archive = self.release(self.core("1.0.0"), checksums=False)
                with zipfile.ZipFile(archive, "a") as zipped:
                    checksum = add_release.CHECKSUMS[kind](zipped.read(jar)).hexdigest()
                    zipped.writestr(f"{jar}.{kind}", checksum)
                    zipped.writestr(f"{jar}.{kind}.asc", "a signature")
                self.refused("signature of a checksum", archive)
        self.assertEqual([], self.published())

    def test_a_signature_or_checksum_of_nothing_is_refused(self):
        base = "com/lokalapps/sdk/core/core-runtime/1.0.0/core-runtime-1.0.0"
        self.refused("signature of a file that isn't in the archive", self.release(self.core("1.0.0"), extra={base + "-extra.jar.asc": b"x"}))
        self.refused("checksum of a file that isn't in the archive", self.release(self.core("1.0.0"), extra={base + "-extra.jar.sha1": b"x"}))

    def test_with_no_keys_nothing_is_added(self):
        (self.root / "keys" / "lokal.asc").unlink()
        self.refused("No public keys", self.release(self.core("1.0.0")))

    # --- Archives that aren't a release -------------------------------------------------------------------------------

    def test_paths_that_leave_the_repository_are_refused(self):
        for path in ("../outside.jar", "/etc/passwd", "com/lokalapps/sdk/core/../../x/1.0.0/x-1.0.0.jar", "com\\lokalapps\\x"):
            with self.subTest(path=path):
                self.refused("isn't|plain name", self.release(self.core("1.0.0"), extra={path: b"x"}))

    def test_a_file_that_is_not_named_for_its_artifact_and_version_is_refused(self):
        path = "com/lokalapps/sdk/core/core-runtime/1.0.0/other-1.0.0.jar"
        self.refused("must be named core-runtime-1.0.0", self.release(self.core("1.0.0"), extra={path: b"x"}))

    def test_a_symbolic_link_is_refused(self):
        archive = self.release(self.core("1.0.0"))
        link = zipfile.ZipInfo("com/lokalapps/sdk/core/core-runtime/1.0.0/core-runtime-1.0.0-link.jar")
        link.external_attr = 0o120777 << 16
        with zipfile.ZipFile(archive, "a") as zipped:
            zipped.writestr(link, "/etc/passwd")
        self.refused("isn't an ordinary file", archive)

    def test_something_that_is_not_a_zip_or_is_empty_is_refused(self):
        not_a_zip = self.scratch / "not-a-zip.zip"
        not_a_zip.write_text("hello")
        self.refused("isn't a zip file", not_a_zip)
        empty = self.scratch / "empty.zip"
        zipfile.ZipFile(empty, "w").close()
        self.refused("empty", empty)

    def test_an_archive_as_gradle_makes_it_is_added(self):
        # Gradle's has an entry for each folder, a checksum of each signature, and its own list of the one version.
        files = self.core("1.0.0")
        base = "com/lokalapps/sdk/core/core-runtime"
        archive = self.release(files, extra={f"{base}/maven-metadata.xml": b"<metadata/>", f"{base}/maven-metadata.xml.sha1": b"0"})
        with zipfile.ZipFile(archive, "a") as zipped:
            for folder in ("com/", "com/lokalapps/", "com/lokalapps/sdk/", "com/lokalapps/sdk/core/", f"{base}/", f"{base}/1.0.0/"):
                zipped.writestr(zipfile.ZipInfo(folder), "")
            names = zipped.namelist()
        self.assertIn(f"{base}/1.0.0/core-runtime-1.0.0.jar.asc.sha1", names)
        self.add(archive)
        self.assertIn(f"{base}/1.0.0/core-runtime-1.0.0.jar.sha512", self.published())
        self.assertNotIn(f"{base}/1.0.0/core-runtime-1.0.0.jar.asc.sha1", self.published())

    def test_the_whole_releases_size_is_what_really_unpacks(self):
        limit = add_release.MAX_RELEASE_BYTES
        add_release.MAX_RELEASE_BYTES = 30
        try:
            self.refused("unpacks to more than 30 bytes", self.release(self.core("1.0.0")))
        finally:
            add_release.MAX_RELEASE_BYTES = limit

    def test_a_file_over_the_size_limit_is_refused(self):
        limit = add_release.MAX_FILE_BYTES
        add_release.MAX_FILE_BYTES = 10
        try:
            self.refused("the most allowed is 10", self.release(self.core("1.0.0")))
        finally:
            add_release.MAX_FILE_BYTES = limit


class CheckPublishedTest(ReleaseTestCase):
    """What's on the published branch is checked again before it's put online, however it got there."""

    def setUp(self):
        super().setUp()
        (self.published_folder / "index.html").write_text("<h1>Lokal's Maven repository</h1>")
        (self.published_folder / ".nojekyll").write_text("")
        self.add(self.release({**self.core("1.0.0"), **self.core("1.0.0", "core-settings")}))
        self.add(self.release(self.core("1.1.0")), version="1.1.0")
        self.runtime = self.published_folder / "com/lokalapps/sdk/core/core-runtime"

    def check(self) -> str:
        return check_published.check_published(self.published_folder, root=self.root)

    def test_what_add_release_put_there_passes(self):
        self.assertIn("of 2 artifacts", self.check())

    def test_an_empty_repository_passes(self):
        shutil.rmtree(self.published_folder / "com")
        self.assertIn("of 0 artifacts", self.check())

    def test_a_file_put_there_without_a_signature_is_found(self):
        (self.runtime / "1.1.0/core-runtime-1.1.0-extra.jar").write_bytes(b"not Lokal's")
        with self.assertRaisesRegex(Refused, "isn't signed"):
            self.check()

    def test_a_file_changed_after_it_was_published_is_found(self):
        jar = self.runtime / "1.0.0/core-runtime-1.0.0.jar"
        jar.write_bytes(b"something else")
        with self.assertRaisesRegex(Refused, "doesn't match core-runtime-1.0.0.jar"):
            self.check()
        # Also when its checksums are changed to match: the signature is what can't be made again.
        add_release.write_checksums(jar)
        with self.assertRaisesRegex(Refused, "isn't a good one from a key in keys/"):
            self.check()

    def test_a_version_signed_by_someone_else_is_found(self):
        stranger = self.release(self.core("2.0.0"), signer=self.stranger, checksums=False)
        with zipfile.ZipFile(stranger) as zipped:
            zipped.extractall(self.published_folder)
        with self.assertRaisesRegex(Refused, "isn't a good one from a key in keys/"):
            self.check()

    def test_a_file_under_a_group_nobody_may_publish_is_found(self):
        other = self.release(self.core("1.0.0", group="com/example/other"), checksums=False)
        with zipfile.ZipFile(other) as zipped:
            zipped.extractall(self.published_folder)
        with self.assertRaisesRegex(Refused, "nobody in publishers.json may publish"):
            self.check()

    def test_anything_that_is_not_a_librarys_file_is_found(self):
        (self.published_folder / "notes.txt").write_text("hello")
        with self.assertRaisesRegex(Refused, "isn't group/artifact/version/file"):
            self.check()

    def test_a_symbolic_link_is_found(self):
        (self.runtime / "1.0.0/core-runtime-1.0.0-link.jar").symlink_to("/etc/passwd")
        with self.assertRaisesRegex(Refused, "symbolic link"):
            self.check()

    def test_a_version_list_that_is_not_the_one_written_here_is_found(self):
        listing = self.runtime / "maven-metadata.xml"
        original = listing.read_text()
        one = "      <version>1.1.0</version>\n"
        changes = {
            "hides a version": original.replace(one, ""),
            "invents a version": original.replace(one, one + "      <version>9.9.9</version>\n"),
            # Every version is there for a search of the text, and none for Maven.
            "has its versions in a comment": original.replace("    <versions>\n", "    <versions>\n<!--\n").replace("    </versions>", "-->\n    </versions>"),
            "names another latest version": original.replace("<latest>1.1.0</latest>", "<latest>1.0.0</latest>"),
            "names another artifact": original.replace("<artifactId>core-runtime</artifactId>", "<artifactId>core-settings</artifactId>"),
            "has more after it": original + "<!-- more -->\n",
            "has no time": original.replace(original[original.index("    <lastUpdated>"):original.index("  </versioning>")], ""),
            "isn't XML": "not a list",
        }
        self.assertEqual(len(changes), len(set(changes.values())), "each change is a different text")
        for what, changed in changes.items():
            with self.subTest(what):
                self.assertNotEqual(original, changed)
                listing.write_text(changed)
                add_release.write_checksums(listing)
                with self.assertRaisesRegex(Refused, r"isn't the list of the versions there \(1.0.0, 1.1.0\)"):
                    self.check()

    def test_a_version_list_written_at_another_time_passes(self):
        listing = self.runtime / "maven-metadata.xml"
        original = listing.read_text()
        start = original.index("<lastUpdated>") + len("<lastUpdated>")
        listing.write_text(original[:start] + "20300101000000" + original[start + 14:])
        add_release.write_checksums(listing)
        self.assertIn("of 2 artifacts", self.check())

    def test_what_the_landing_page_says_is_not_checked_because_it_is_not_served(self):
        (self.published_folder / "index.html").write_text("anything")
        self.assertIn("of 2 artifacts", self.check())

    def test_a_version_list_changed_without_its_checksums_is_found(self):
        (self.runtime / "maven-metadata.xml.sha256").write_text("0" * 64)
        with self.assertRaisesRegex(Refused, "maven-metadata.xml.sha256 doesn't match"):
            self.check()

    def test_a_version_list_where_there_is_no_library_is_found(self):
        (self.published_folder / "com" / "maven-metadata.xml").write_text("<metadata/>")
        with self.assertRaisesRegex(Refused, "isn't in a library's folder"):
            self.check()


class VersionOrderTest(unittest.TestCase):
    def test_versions_sort_as_releases_go(self):
        ordered = ["0.9.0", "1.0.0-alpha.2", "1.0.0-alpha.10", "1.0.0-beta.1", "1.0.0-rc.1", "1.0.0-rc.2", "1.0.0", "1.0.1", "1.2.0", "1.10.0", "2.0.0"]
        self.assertEqual(ordered, sorted(reversed(ordered), key=add_release.version_key))

    def test_versions_that_order_the_same_are_listed_by_name_however_the_folder_lists_them(self):
        with tempfile.TemporaryDirectory() as scratch:
            versions = ["1.0.0-rc-1", "1.0.0-rc.1"]  # Not two that differ by case: some disks keep only one of those.
            self.assertEqual(1, len({add_release.version_key(version) for version in versions}))
            for version in versions:
                folder = Path(scratch) / version
                folder.mkdir()
                (folder / f"core-{version}.pom").write_text("")
            for listed in (versions, list(reversed(versions))):
                with mock.patch.object(Path, "iterdir", lambda self, listed=listed: iter([self / name for name in listed])):
                    self.assertEqual(versions, add_release.published_versions(Path(scratch), "core"))


if __name__ == "__main__":
    unittest.main()
