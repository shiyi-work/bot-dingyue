"""Offline checks. Run python -m unittest discover -s .github/actions/s3-artifact."""
from contextlib import chdir
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import transfer


class Store:
    def __init__(self):
        self.objects = {}

    def upload_file(self, file, bucket, key, ExtraArgs):
        self.objects[key] = (Path(file).read_bytes(), ExtraArgs)

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix):
        for key in self.objects:
            if key.startswith(Prefix):
                yield {"Contents": [{"Key": key}]}

    def head_object(self, Bucket, Key):
        return self.objects[Key][1]

    def download_file(self, bucket, key, file):
        Path(file).write_bytes(self.objects[key][0])


class Transfer(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.source = self.folder / "build"
        self.source.mkdir()
        self.dest = self.folder / "output"
        self.prefix = "v1/42/123/"
        self.store = Store()
        context = patch.dict(os.environ, GITHUB_OUTPUT=str(self.folder / "outputs"),
                             GITHUB_SHA="a" * 40, GITHUB_RUN_ATTEMPT="1",
                             ARTIFACT_DAYS="7", ARTIFACT_LEVEL="0",
                             ARTIFACT_NAME="app", ARTIFACT_MERGE="false",
                             ARTIFACT_PATTERN="", ARTIFACT_ID="", ARTIFACT_SHA256="",
                             ARTIFACT_PATH=str(self.source))
        context.start()
        self.addCleanup(context.stop)

    def send(self):
        transfer.upload(self.store, "bucket", self.prefix, self.folder)
        self.outputs = dict(line.split("=", 1) for line in Path(os.environ["GITHUB_OUTPUT"]).read_text().splitlines())

    def receive(self):
        os.environ["ARTIFACT_PATH"] = str(self.dest)
        if not os.environ["ARTIFACT_PATTERN"] and hasattr(self, "outputs"):
            os.environ.update(ARTIFACT_ID=self.outputs["artifact-id"],
                              ARTIFACT_SHA256=self.outputs["artifact-sha256"])
        transfer.download(self.store, "bucket", self.prefix, self.folder)

    def test_retry_uses_original_key_and_build_digest(self):
        (self.source / "file").write_text("original")
        self.send()
        original = self.outputs
        os.environ["GITHUB_RUN_ATTEMPT"] = "2"
        (self.source / "file").write_text("different")
        self.send()
        newer = self.outputs
        self.outputs = original
        with patch.object(self.store, "get_paginator", side_effect=AssertionError):
            self.receive()
        self.assertEqual((self.dest / "file").read_text(), "original")
        self.dest = self.folder / "second"
        self.store.objects[original["artifact-id"]] = self.store.objects[newer["artifact-id"]]
        with self.assertRaisesRegex(ValueError, "digest"):
            self.receive()
        self.assertFalse(self.dest.exists())

    def test_named_download_requires_both_build_outputs(self):
        (self.source / "file").write_text("original")
        self.send()
        for key, digest in (("", ""), ("", self.outputs["artifact-sha256"]),
                            (self.outputs["artifact-id"], ""), (self.outputs["artifact-id"], "bad")):
            with self.subTest(key=key, digest=digest):
                self.outputs = {"artifact-id": key, "artifact-sha256": digest}
                with self.assertRaisesRegex(ValueError, "build outputs"):
                    self.receive()
                self.assertFalse(self.dest.exists())

    def test_exact_retry_and_retention(self):
        (self.source / "file").write_bytes(b"ok")
        (self.source / ".hidden").write_bytes(b"ignore")
        self.send()
        key = self.prefix + "1/app.zip"
        self.assertEqual(self.store.objects[key][1]["Tagging"], "retention=7")
        os.environ.update(GITHUB_RUN_ATTEMPT="2", ARTIFACT_NAME="", ARTIFACT_ID=key)
        self.receive()
        self.assertEqual((self.dest / "file").read_bytes(), b"ok")
        self.assertFalse((self.dest / ".hidden").exists())

    def test_scope_and_retry(self):
        objects = ["v1/11/123/1/app.zip", "v1/42/124/1/app.zip",
                   self.prefix + "3/app.zip", self.prefix + "1/app.zip", self.prefix + "2/app.zip"]
        actual = transfer.select(objects, self.prefix, 2, "app", "", "")
        self.assertEqual(actual["app"], self.prefix + "2/app.zip")
        with self.assertRaises(FileNotFoundError):
            transfer.select(objects, self.prefix, 2, "", "", objects[0])

    def test_glob_and_merge(self):
        for arch in ("amd64", "arm64"):
            (self.source / arch).write_text(arch)
            os.environ.update(ARTIFACT_NAME="bin-" + arch, ARTIFACT_PATH=str(self.source / arch))
            self.send()
        os.environ.update(ARTIFACT_NAME="", ARTIFACT_PATTERN="bin-*", ARTIFACT_MERGE="true")
        self.receive()
        self.assertEqual(sorted(f.name for f in self.dest.iterdir()), ["amd64", "arm64"])

    def test_same_member_is_isolated_by_artifact_unless_merged(self):
        member = Path("dist/app.js")
        (self.source / member.parent).mkdir()
        for label in ("bin-amd64", "bin-arm64"):
            (self.source / member).write_text(label)
            os.environ["ARTIFACT_NAME"] = label
            self.send()
        os.environ.update(ARTIFACT_NAME="", ARTIFACT_PATTERN="bin-*")
        self.receive()
        for label in ("bin-amd64", "bin-arm64"):
            self.assertEqual((self.dest / label / member).read_text(), label)

        self.dest = self.folder / "merged"
        os.environ["ARTIFACT_MERGE"] = "true"
        with self.assertRaisesRegex(ValueError, "duplicate output path"):
            self.receive()
        self.assertFalse(self.dest.exists())

    def test_partial_input_is_an_error_even_if_another_path_matched(self):
        good = self.source / "good"
        good.write_bytes(b"ok")
        empty = self.source / "empty"
        empty.mkdir()
        for missing in ("missing.txt", "missing-dir/", "*.absent", "empty", "missing/*.zip"):
            for first in ("", f"{good}\n"):
                with self.subTest(missing=missing, mixed=bool(first)):
                    os.environ["ARTIFACT_PATH"] = first + str(self.source / missing)
                    with self.assertRaises(FileNotFoundError):
                        self.send()
                    self.assertFalse(self.store.objects)

    def test_unreadable_subdirectory_aborts_the_entire_upload(self):
        (self.source / "visible").write_bytes(b"ok")
        blocked = self.source / "blocked"
        blocked.mkdir()
        (blocked / "missing").write_bytes(b"required")
        scandir = os.scandir

        def scan(path):
            if Path(path) == blocked:
                raise PermissionError("unreadable directory")
            return scandir(path)

        with patch.object(os, "scandir", scan), self.assertRaises(PermissionError):
            self.send()
        self.assertFalse(self.store.objects)
        self.assertFalse(Path(os.environ["GITHUB_OUTPUT"]).exists())

    def test_empty_release_never_produces_an_artifact(self):
        for paths in ("", "   \n", str(self.source)):
            with self.subTest(paths=paths):
                os.environ["ARTIFACT_PATH"] = paths
                with self.assertRaises(FileNotFoundError):
                    self.send()
                self.assertFalse(self.store.objects)
                self.assertFalse(Path(os.environ["GITHUB_OUTPUT"]).exists())
        with self.assertRaisesRegex(ValueError, "build outputs"):
            self.receive()
        self.assertFalse(self.dest.exists())

    def test_relative_destination_and_existing_output(self):
        (self.source / "file").write_text("ok")
        self.send()
        with chdir(self.folder):
            self.dest = Path("nested/output")
            self.receive()
            self.assertEqual((self.dest / "file").read_text(), "ok")
            (self.dest / "file").write_text("keep")
            with self.assertRaises(FileExistsError):
                self.receive()
            self.assertEqual((self.dest / "file").read_text(), "keep")

    def test_failed_second_download_leaves_no_partial_output_and_can_retry(self):
        for name in ("one", "two"):
            (self.source / "file").write_text(name)
            os.environ["ARTIFACT_NAME"] = name
            self.send()
        os.environ.update(ARTIFACT_NAME="", ARTIFACT_PATTERN="*")
        key = self.prefix + "1/two.zip"
        valid, meta = self.store.objects[key]
        self.store.objects[key] = (b"truncated", meta)
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.receive()
        self.assertFalse(self.dest.exists())
        self.store.objects[key] = (valid, meta)
        self.receive()
        for name in ("one", "two"):
            self.assertEqual((self.dest / name / "file").read_text(), name)

    def test_unknown_operation_is_rejected_before_loading_the_sdk(self):
        with patch.dict(os.environ, {"ARTIFACT_OP": "check-new"}, clear=True):
            with self.assertRaisesRegex(ValueError, "Invalid artifact operation"):
                transfer.main()

    def test_missing_and_mismatch(self):
        with self.assertRaises(FileNotFoundError):
            self.send()
        (self.source / "test").write_text("fixture")
        self.send()
        meta = next(iter(self.store.objects.values()))[1]["Metadata"]
        for key in ("sha256", "revision"):
            with patch.dict(meta, {key: "bad"}), self.assertRaises(ValueError):
                self.receive()
            self.assertFalse(self.dest.exists())

    def test_reject_paths(self):
        empty = self.folder / "empty.zip"
        with zipfile.ZipFile(empty, "w"):
            pass
        with self.assertRaisesRegex(ValueError, "Empty artifact"):
            transfer.extract(empty, self.dest, set())
        for name in ("../x", "/x", "x/../y", "x\\y", "c:bad"):
            archive = self.folder / "bad.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr(name, "fixture")
            with self.assertRaises(ValueError):
                transfer.extract(archive, self.dest, set())

    def test_glob_roots_and_metadata(self):
        for name in ("a.txt", "b.txt", "ignore.log"):
            (self.source / name).write_text("ok")
        os.environ["ARTIFACT_PATH"] = str(self.source / "*.txt")
        self.send()
        record = next(iter(self.store.objects.values()))[1]
        del record["Metadata"]
        with self.assertRaisesRegex(ValueError, "metadata"):
            self.receive()
        with zipfile.ZipFile(self.folder / "artifact.zip") as z:
            self.assertEqual(sorted(z.namelist()), ["a.txt", "b.txt"])

    def test_regular_files_only(self):
        for name in ("dir/", "non:portable", "dir/../file"):
            with self.assertRaises(ValueError):
                transfer.member_parts(name)
        if os.name != "nt":
            (self.source / "link").symlink_to(self.folder, target_is_directory=True)
            with self.assertRaises(ValueError):
                self.send()

    def test_both_writes_are_conditional(self):
        from unittest.mock import Mock
        client = Mock()
        transfer.protect_writes(client)
        operations = set()
        for registration in client.meta.events.register.call_args_list:
            event, handler = registration.args
            params = {}
            handler(params)
            self.assertEqual(params["IfNoneMatch"], "*")
            operations.add(event.rsplit(".", 1)[-1])
        self.assertEqual(operations, {"PutObject", "CompleteMultipartUpload"})

    def test_common_directory_root(self):
        other = self.folder / "other"
        other.mkdir()
        for base in (self.source, other):
            (base / "same").write_text(base.name)
        self.assertEqual([name for _, name in transfer.files(str(self.source))], ["same"])
        paths = f"{self.source}\n{other}"
        self.assertEqual(sorted(name for _, name in transfer.files(paths)), ["build/same", "other/same"])

    def test_nonportable_input_is_rejected_before_upload(self):
        if os.name == "nt":
            self.skipTest("Windows rejects these filenames")
        for name in ("report:latest", "report\\data"):
            path = self.source / name
            path.write_bytes(b"test")
            with self.assertRaises(ValueError):
                self.send()
            self.assertFalse(self.store.objects)
            path.unlink()

    def test_retention_tags_and_corrupt_object(self):
        (self.source / "binary").write_bytes(b"ok")
        for days in (1, 3, 7, 14, 30, 90):
            os.environ.update(ARTIFACT_NAME=f"app-{days}", ARTIFACT_DAYS=str(days))
            self.send()
            key = self.prefix + f"1/app-{days}.zip"
            meta = self.store.objects[key][1]
            self.assertEqual(meta["Tagging"], f"retention={days}")
        self.store.objects[key] = (b"corrupted", meta)
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.receive()
        self.assertFalse(self.dest.exists())
