"""只用合成发行附件和内存客户端验证发布交接。"""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import warnings
import zipfile

import transfer
from scripts import build_fuwu_release as builder


BUCKET = "test-only-release-bucket"
VERSION = "0.1.1"
REVISION = "a" * 40
KEY = "bot-dingyue/v1/42/123/1/bot-dingyue-release.zip"
VERSION_ID = "example.v1-1"
PACKAGE = f"bot-dingyue-python-{VERSION}.tar.gz"
ASSETS = ("manifest.json", "SHA256SUMS", PACKAGE)
INVALID = (ValueError, RuntimeError, OSError, transfer.release.ReleaseError)


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.src = self.root / "build/bot-dingyue-release"
        self.dest = self.root / "publish/bot-dingyue-release"
        self.dest.parent.mkdir()
        self.output = self.root / "outputs"
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_OUTPUT": str(self.output), "GITHUB_SHA": REVISION,
            "GITHUB_REPOSITORY": "shiyi-work/bot-dingyue", "GITHUB_REPOSITORY_ID": "42",
            "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_JOB": "release-frontend",
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
            "GITHUB_WORKFLOW_REF": "shiyi-work/bot-dingyue/.github/workflows/fuwu-release.yml@refs/heads/main",
            "RUNNER_TEMP": str(self.src.parent), "ARTIFACT_BUCKET": BUCKET, "ARTIFACT_REGION": "ap-southeast-1",
            "ARTIFACT_OP": "upload", "ARTIFACT_VERSION": VERSION, "ARTIFACT_ID": "",
            "ARTIFACT_SHA256": "", "ARTIFACT_VERSION_ID": "",
        }, clear=True))
        self.enterContext(patch.object(transfer, "BUCKET_SHA256", hashlib.sha256(BUCKET.encode()).hexdigest()))
        # 替身没有列举、按名称检索、清理或分段上传接口。
        self.store = Mock(spec_set=["put_object", "get_object"])
        self.client = self.enterContext(patch.object(transfer, "s3_client", return_value=self.store))
        self.store.put_object.side_effect = self.put
        self.store.get_object.side_effect = self.get
        self.build()

    def build(self):
        # 真实打包逻辑读取合成的源码与前端文件，不接触本地配置和 Git。
        dist = self.root / "dist"
        dist.mkdir()
        (dist / "index.html").write_bytes(b"example")
        files = {"pyproject.toml": (f'[project]\nversion="{VERSION}"'.encode(), 0o644)}
        with patch.object(builder, "source_files", return_value=files), patch.object(builder, "git", return_value=b"1"):
            builder.build_release(repository=self.root, version=VERSION, revision=REVISION,
                                  output=self.src, frontend_dist=dist)

    def put(self, *, Body, **params):
        self.archive = Body.read()
        self.metadata = params["Metadata"]
        return {"VersionId": VERSION_ID}

    def get(self, *, Bucket, Key, VersionId):
        return {"Body": io.BytesIO(self.archive), "Metadata": self.metadata, "VersionId": VersionId,
                "ContentLength": len(self.archive)}

    def outputs(self):
        return dict(line.split("=", 1) for line in self.output.read_text().splitlines())

    def prepare_download(self):
        transfer.main()
        outputs = self.outputs()
        self.output.unlink()
        os.environ.update(ARTIFACT_OP="download", GITHUB_JOB="publish", RUNNER_TEMP=str(self.dest.parent),
                          ARTIFACT_ID=outputs["artifact-id"], ARTIFACT_SHA256=outputs["artifact-sha256"],
                          ARTIFACT_VERSION_ID=outputs["artifact-version-id"])
        self.client.reset_mock()
        self.store.reset_mock()

    def assert_invalid_context(self, **values):
        for step in (transfer.preflight, transfer.main):
            with self.subTest(step=step.__name__, change=values), patch.dict(os.environ, values):
                with self.assertRaises(INVALID):
                    step()
                self.assertFalse(self.output.exists())
                self.client.assert_not_called()

    def assert_policy(self, *statements):
        transfer.preflight()
        self.client.assert_not_called()
        policy = json.loads(self.outputs()["session-policy"])
        self.output.unlink()
        scope = {"Effect": "Allow", "Resource": f"arn:aws:s3:::{BUCKET}/{KEY}"}
        self.assertEqual(policy, {"Version": "2012-10-17", "Statement": [{**scope, **s} for s in statements]})

    def test_preflight_upload_is_scoped_to_this_attempt_only(self):
        self.assert_policy(
            {"Action": ["s3:PutObject", "s3:PutObjectAcl"],
             "Condition": {"StringEquals": {"s3:x-amz-acl": "bucket-owner-full-control"}}},
            {"Action": ["s3:PutObjectTagging"]},
        )

    def test_preflight_retry_can_read_only_original_object_version(self):
        self.prepare_download()
        os.environ["GITHUB_RUN_ATTEMPT"] = "3"
        self.assert_policy({"Action": ["s3:GetObjectVersion"],
                            "Condition": {"StringEquals": {"s3:VersionId": VERSION_ID}}})

    def test_reject_untrusted_context_before_loading_sdk(self):
        for field, value in (
            ("GITHUB_REPOSITORY", "shiyi-log/bot-dingyue"), ("GITHUB_REPOSITORY", "shiyi-work/other"),
            ("GITHUB_EVENT_NAME", "push"), ("GITHUB_EVENT_NAME", "pull_request"),
            ("GITHUB_REF", "refs/heads/topic"), ("GITHUB_WORKFLOW_REF", os.environ["GITHUB_WORKFLOW_REF"] + ".bak"),
            ("GITHUB_JOB", "publish"), ("GITHUB_SHA", REVISION[:-1]), ("ARTIFACT_OP", "list"),
            ("ARTIFACT_VERSION", "../0.1.1"), ("ARTIFACT_BUCKET", "other-bucket"),
            ("ARTIFACT_REGION", "us-east-1"),
        ):
            self.assert_invalid_context(**{field: value})

    def test_identifiers_are_canonical_positive_numbers(self):
        for field in ("GITHUB_REPOSITORY_ID", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
            for value in ("", "0", "01", "1/../2", "2*", "1\n", "１"):
                self.assert_invalid_context(**{field: value})

    def test_reject_out_of_scope_or_unbound_download(self):
        self.prepare_download()
        for key in ("", KEY.removeprefix("bot-dingyue/"), "other/" + KEY, KEY.upper(),
                    KEY.replace("/42/", "/41/"), KEY.replace("/123/", "/124/"), KEY.replace("/1/", "/2/"),
                    KEY.replace("/1/", "/01/"), KEY.replace("/1/", "/../"), KEY.replace("/1/", "/*/"),
                    KEY.replace("release.zip", "other.zip"), KEY + "\n"):
            self.assert_invalid_context(ARTIFACT_ID=key)
        for field, value in (("GITHUB_JOB", "release-frontend"), ("ARTIFACT_SHA256", ""),
                             ("ARTIFACT_SHA256", "x" * 64), ("ARTIFACT_VERSION_ID", ""),
                             ("ARTIFACT_VERSION_ID", "null"), ("ARTIFACT_VERSION_ID", "x\ny")):
            self.assert_invalid_context(**{field: value})

    def test_upload_grants_only_bucket_owner_control_in_the_single_put(self):
        with patch.dict(os.environ, AWS_DEFAULT_ACL="public-read", ARTIFACT_ACL="public-read"):
            transfer.main()
        self.store.put_object.assert_called_once()
        params = self.store.put_object.call_args.kwargs
        self.assertEqual(params.get("ACL"), "bucket-owner-full-control")
        self.assertFalse(any(name.startswith("Grant") for name in params))

    def test_upload_binds_key_version_revision_and_digest(self):
        transfer.main()
        self.store.put_object.assert_called_once()
        params = self.store.put_object.call_args.kwargs
        digest = hashlib.sha256(self.archive)
        self.assertEqual((params["Bucket"], params["Key"], params["IfNoneMatch"]), (BUCKET, KEY, "*"))
        self.assertEqual(params["Tagging"], "retention=7")
        self.assertEqual(params["ServerSideEncryption"], "AES256")
        self.assertEqual(params["ChecksumSHA256"], base64.b64encode(digest.digest()).decode())
        self.assertEqual(self.metadata, {"revision": REVISION, "sha256": digest.hexdigest()})
        self.assertEqual(self.outputs(), {"artifact-id": KEY, "artifact-version-id": VERSION_ID,
                                          "artifact-sha256": digest.hexdigest()})
        with zipfile.ZipFile(io.BytesIO(self.archive)) as archive:
            self.assertCountEqual(archive.namelist(), ASSETS)

    def test_publisher_retry_uses_original_key_and_version(self):
        self.prepare_download()
        os.environ["GITHUB_RUN_ATTEMPT"] = "2"
        transfer.main()
        self.store.get_object.assert_called_once_with(Bucket=BUCKET, Key=KEY, VersionId=VERSION_ID)
        self.assertCountEqual([p.name for p in self.dest.iterdir()], ASSETS)
        for name in ASSETS:
            self.assertEqual((self.src / name).read_bytes(), (self.dest / name).read_bytes())

    def test_incomplete_or_corrupt_build_is_not_uploaded(self):
        for name in ASSETS:
            path = self.src / name
            original = path.read_bytes()
            path.unlink()
            for content in (None, b"bad"):
                with self.subTest(name=name, content=content):
                    if content is not None:
                        path.write_bytes(content)
                    with self.assertRaises(INVALID):
                        transfer.main()
                    self.store.put_object.assert_not_called()
                    self.assertFalse(self.output.exists())
            path.write_bytes(original)

    def test_mismatched_build_revision_or_version_is_not_uploaded(self):
        for change in ({"GITHUB_SHA": "b" * 40}, {"ARTIFACT_VERSION": "0.1.2"}):
            with self.subTest(change=change), patch.dict(os.environ, change), self.assertRaises(INVALID):
                transfer.main()
        self.store.put_object.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_extra_files_and_subdirectories_are_not_uploaded(self):
        for name in (".env", "example.key", "debug.log", "config.json"):
            extra = self.src / name
            extra.write_bytes(b"fixture")
            with self.subTest(name=name), self.assertRaises(INVALID):
                transfer.main()
            extra.unlink()
        (self.src / "nested").mkdir()
        self.assert_invalid_context()
        self.store.put_object.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_symlink_input_is_rejected(self):
        for path in (self.src / PACKAGE, self.src):
            target = self.root / "outside"
            path.rename(target)
            path.symlink_to(target, target_is_directory=target.is_dir())
            with self.subTest(name=path.name), self.assertRaises(INVALID):
                transfer.main()
            path.unlink()
            target.rename(path)
        self.store.put_object.assert_not_called()

    def test_linked_or_changed_file_is_rejected_before_upload(self):
        source = self.src / PACKAGE
        alias = self.root / "alias"
        alias.hardlink_to(source)
        self.assert_invalid_context()
        alias.unlink()
        validate = transfer.release.validate_artifacts

        def replace_after_check(*args):
            identities = validate(*args)
            source.write_bytes(b"x" * source.stat().st_size)
            return identities

        with patch.object(transfer.release, "validate_artifacts", replace_after_check), self.assertRaises(INVALID):
            transfer.main()
        self.client.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_missing_or_invalid_version_never_emits_upload_outputs(self):
        self.store.put_object.side_effect = None
        for response in ({}, {"VersionId": ""}, {"VersionId": "null"}, {"VersionId": "v\nartifact-id=other"}):
            self.store.put_object.return_value = response
            with self.subTest(response=response), self.assertRaises(INVALID):
                transfer.main()
            self.assertFalse(self.output.exists())

    def test_denied_upload_never_falls_back_to_another_acl(self):
        self.store.put_object.side_effect = PermissionError("AccessDenied")
        with self.assertRaises(PermissionError):
            transfer.main()
        self.store.put_object.assert_called_once()
        self.assertEqual(self.store.put_object.call_args.kwargs["ACL"], "bucket-owner-full-control")
        self.assertFalse(self.output.exists())

    def test_unknown_write_result_does_not_retry_unconditionally(self):
        self.store.put_object.side_effect = TimeoutError
        with self.assertRaises(INVALID):
            transfer.main()
        self.store.put_object.assert_called_once()
        self.assertFalse(self.output.exists())

    def test_existing_destination_and_symlink_are_preserved(self):
        self.prepare_download()
        self.dest.mkdir()
        sentinel = self.dest / "keep"
        sentinel.write_text("keep")
        with self.assertRaises(INVALID):
            transfer.main()
        self.assertEqual(sentinel.read_text(), "keep")
        sentinel.unlink()
        self.dest.rmdir()
        self.dest.symlink_to(self.src, target_is_directory=True)
        with self.assertRaises(INVALID):
            transfer.main()
        self.assertTrue(self.dest.is_symlink())

    def test_response_version_and_metadata_must_match(self):
        self.prepare_download()
        for change in ({"VersionId": "different"}, {"VersionId": "null"}, {"Metadata": {}}, {"ContentLength": 0},
                       {"Metadata": {**self.metadata, "revision": "b" * 40}},
                       {"Metadata": {**self.metadata, "sha256": "c" * 64}}):
            with self.subTest(change=change):
                self.store.get_object.side_effect = lambda updates=change, **kw: {**self.get(**kw), **updates}
                with self.assertRaises(INVALID):
                    transfer.main()
                self.assertFalse(self.dest.exists())

    def test_independent_build_digest_cannot_be_replaced_by_remote_metadata(self):
        self.prepare_download()
        os.environ["ARTIFACT_SHA256"] = "c" * 64
        with self.assertRaises(INVALID):
            transfer.main()
        self.assertFalse(self.dest.exists())

    def test_corrupt_download_leaves_no_partial_output_and_can_retry(self):
        self.prepare_download()
        original = self.archive
        self.archive = original[:-1]
        with self.assertRaises(INVALID):
            transfer.main()
        self.assertFalse(self.dest.exists())
        self.archive = original
        transfer.main()
        self.assertTrue((self.dest / PACKAGE).is_file())

    def assert_rejected_zip(self, entries):
        # 连同生产方摘要一起替换，确保确实走到解压与发行内容校验。
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            for entry, data in entries:
                archive.writestr(entry, data)
        self.archive = buf.getvalue()
        self.metadata["sha256"] = os.environ["ARTIFACT_SHA256"] = hashlib.sha256(self.archive).hexdigest()
        with self.assertRaises(INVALID):
            transfer.main()
        self.assertFalse(self.dest.exists())
        self.assertFalse((self.dest.parent / "escape").exists())

    def test_archive_must_contain_only_verified_release_files(self):
        self.prepare_download()
        entries = [(name, (self.src / name).read_bytes()) for name in ASSETS]
        self.assert_rejected_zip([])
        self.assert_rejected_zip(entries[:-1])
        self.assert_rejected_zip([*entries[:-1], (PACKAGE, b"wrong")])
        for extra in ("../escape", "nested/file", "/absolute", "x\\y", ".env", "x:bad"):
            with self.subTest(extra=extra):
                self.assert_rejected_zip([*entries, (extra, b"fixture")])

    def test_links_and_duplicate_entries_cannot_replace_assets(self):
        self.prepare_download()
        entries = [(name, (self.src / name).read_bytes()) for name in ASSETS]
        link = zipfile.ZipInfo(PACKAGE)
        link.external_attr = 0o120777 << 16
        self.assert_rejected_zip([*entries[:-1], (link, entries[-1][1])])
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", "Duplicate name:", UserWarning)
            self.assert_rejected_zip([*entries, entries[-1]])
