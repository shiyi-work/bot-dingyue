import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from scripts.publish_fuwu_release import GitHub, ReleaseError, asset_identity, main, publish_release


VERSION = "0.0.1"
TAG = f"v{VERSION}"
REVISION = "a" * 40
PACKAGE = f"bot-dingyue-python-{VERSION}.tar.gz"
NAMES = ["manifest.json", "SHA256SUMS", PACKAGE]


def record(tag, *, draft):
    return {"id": 123, "tag_name": tag, "draft": draft, "prerelease": False}


class FakeGitHub:
    def __init__(self):
        self.tags = {}
        self.drafts = {}
        self.stable = []
        self.assets = []
        self.fail_after_upload = None
        self.tag_after_upload = REVISION
        self.writes = []

    def releases(self):
        return [*self.stable, *self.drafts.values()]

    def tag_revision(self, tag):
        return self.tags.get(tag)

    def create_tag(self, tag, revision):
        self.writes.append(("tag", tag, revision))
        self.tags[tag] = revision

    def create_draft(self, tag, revision):
        self.writes.append(("draft", tag, revision))
        self.drafts[tag] = record(tag, draft=True)
        return self.drafts[tag]

    def release_assets(self, release_id):
        return self.assets.copy()

    def upload(self, release_id, path):
        self.writes.append(("upload", release_id, path.name))
        size, digest = asset_identity(path)
        self.assets.append({"name": path.name, "size": size, "digest": f"sha256:{digest}", "state": "uploaded"})
        self.tags[TAG] = self.tag_after_upload
        if path.name == self.fail_after_upload:
            raise ReleaseError("upload response lost")

    def publish(self, release_id):
        self.writes.append(("publish", release_id))
        self.drafts.pop(TAG)
        published = record(TAG, draft=False)
        self.stable.append(published)
        return published


class PublishReleaseTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.directory = Path(workspace.name)
        self.github = FakeGitHub()
        package = b"test package from a checked release build"
        digest = hashlib.sha256(package).hexdigest()
        sums = f"{digest}  {PACKAGE}\n".encode()
        (self.directory / PACKAGE).write_bytes(package)
        (self.directory / "SHA256SUMS").write_bytes(sums)
        self.manifest = {
            "schemaVersion": 1,
            "project": "bot-dingyue",
            "repository": "shiyi-work/bot-dingyue",
            "version": VERSION,
            "tag": TAG,
            "revision": REVISION,
            "releaseId": f"bot-dingyue-{TAG}",
            "channel": "stable",
            "draft": False,
            "prerelease": False,
            "assets": {"python": [{"name": PACKAGE, "path": PACKAGE, "size": len(package), "sha256": digest}]},
            "checksums": {"name": "SHA256SUMS", "sha256": hashlib.sha256(sums).hexdigest(), "entries": {PACKAGE: digest}},
        }
        self.write_manifest()

    def write_manifest(self):
        (self.directory / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def publish(self):
        return publish_release(self.github, self.directory, VERSION, REVISION)

    def test_uploads_and_verifies_all_assets_before_publishing(self):
        self.assertIn("已正式发布", self.publish())
        self.assertEqual(self.github.writes, [
            ("tag", TAG, REVISION),
            ("draft", TAG, REVISION),
            *(("upload", 123, name) for name in NAMES),
            ("publish", 123),
        ])
        self.assertNotIn(TAG, self.github.drafts)

    def test_existing_formal_release_with_same_assets_is_a_read_only_replay(self):
        self.publish()
        self.github.writes.clear()
        self.github.stable.append(record("v0.0.2", draft=False))
        self.assertIn("已包含相同制品", self.publish())
        self.assertEqual(self.github.writes, [])

    def test_rerun_resumes_matching_draft_after_upload_response_was_lost(self):
        self.github.fail_after_upload = "SHA256SUMS"
        with self.assertRaisesRegex(ReleaseError, "response lost"):
            self.publish()
        self.assertIn(TAG, self.github.drafts)
        self.github.writes.clear()
        self.github.fail_after_upload = None
        self.publish()
        self.assertEqual(self.github.writes, [("upload", 123, PACKAGE), ("publish", 123)])

    def test_vetoes_an_existing_formal_release_without_assets(self):
        self.github.tags[TAG] = REVISION
        self.github.stable.append(record(TAG, draft=False))
        with self.assertRaisesRegex(ReleaseError, "正式发行.*缺少制品"):
            self.publish()
        self.assertEqual(self.github.writes, [])

    def test_fails_without_writing_if_a_draft_asset_differs(self):
        self.github.tags[TAG] = REVISION
        self.github.drafts[TAG] = record(TAG, draft=True)
        size, _ = asset_identity(self.directory / PACKAGE)
        self.github.assets.append({"name": PACKAGE, "size": size, "digest": "sha256:" + "0" * 64, "state": "uploaded"})
        with self.assertRaisesRegex(ReleaseError, "摘要不匹配"):
            self.publish()
        self.assertEqual(self.github.writes, [])

    def test_tag_move_leaves_the_draft_unpublished(self):
        self.github.tag_after_upload = "b" * 40
        with self.assertRaisesRegex(ReleaseError, "标签.*提交不匹配"):
            self.publish()
        self.assertIn(TAG, self.github.drafts)
        self.assertNotIn(("publish", 123), self.github.writes)

    def test_ref_points_at_another_revision(self):
        self.github.tags[TAG] = "b" * 40
        with self.assertRaisesRegex(ReleaseError, "已指向其他提交"):
            self.publish()
        self.assertEqual(self.github.writes, [])

    def test_an_older_version_cannot_become_latest(self):
        self.github.stable.append(record("v0.0.10", draft=False))
        with self.assertRaisesRegex(ReleaseError, "必须高于已正式发布的 v0.0.10"):
            self.publish()
        self.assertEqual(self.github.writes, [])

    def test_legacy_and_personal_manifest_identities_are_rejected_before_remote_calls(self):
        with patch.object(self.github, "releases", side_effect=AssertionError("remote call")):
            for key, value in (
                ("repository", "shiyi-work/bot"),
                ("repository", "shiyi-log/bot-dingyue"),
                ("project", "bot"),
                ("releaseId", f"bot-{TAG}"),
            ):
                with self.subTest(key=key, value=value), patch.dict(self.manifest, {key: value}):
                    self.write_manifest()
                    with self.assertRaisesRegex(ReleaseError, "版本或提交不匹配"):
                        self.publish()
        self.assertEqual(self.github.writes, [])

    def test_legacy_workflow_cannot_invoke_publisher(self):
        args = ["release", "--version", VERSION, "--revision", REVISION, "--artifacts", str(self.directory)]
        with (
            patch.dict(os.environ, GITHUB_REPOSITORY="shiyi-work/bot"),
            patch("sys.argv", args),
            patch("sys.stderr"),
            patch.object(GitHub, "request", side_effect=AssertionError("remote call")),
            self.assertRaises(SystemExit) as exit_code,
        ):
            main()
        self.assertEqual(exit_code.exception.code, 1)

    def test_local_package_or_revision_mismatch_fails_before_remote_calls(self):
        self.manifest["revision"] = "0" * 40
        self.write_manifest()
        with patch.object(self.github, "releases", side_effect=AssertionError("remote call")):
            with self.assertRaisesRegex(ReleaseError, "版本或提交不匹配"):
                self.publish()
            (self.directory / PACKAGE).write_bytes(b"modified local package")
            with self.assertRaisesRegex(ReleaseError, "SHA256SUMS 与 Bot 发行包不匹配"):
                self.publish()


class GitHubAdapterTests(unittest.TestCase):
    def test_tag_lookup_ignores_prefix_matches_and_peels_annotated_tag(self):
        tag_object = "b" * 40
        with patch.object(GitHub, "request", side_effect=[
            [
                {"ref": f"refs/tags/{TAG}-extra", "object": {"type": "commit", "sha": "c" * 40}},
                {"ref": f"refs/tags/{TAG}", "object": {"type": "tag", "sha": tag_object}},
            ],
            {"object": {"type": "commit", "sha": REVISION}},
        ]) as request:
            self.assertEqual(GitHub().tag_revision(TAG), REVISION)
        self.assertEqual(request.call_args.args[1], f"repos/shiyi-work/bot-dingyue/git/tags/{tag_object}")

    def test_tag_draft_and_publication_target_the_organization_repository(self):
        github = GitHub()
        with patch.object(github, "request") as request:
            github.create_tag(TAG, REVISION)
            github.create_draft(TAG, REVISION)
            github.publish(123)
        self.assertEqual([call.args[1] for call in request.call_args_list], [
            "repos/shiyi-work/bot-dingyue/git/refs",
            "repos/shiyi-work/bot-dingyue/releases",
            "repos/shiyi-work/bot-dingyue/releases/123",
        ])

    def test_upload_uses_github_binary_endpoint(self):
        with patch("scripts.publish_fuwu_release.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as run:
            GitHub().upload(123, Path(PACKAGE))
        command = run.call_args.args[0]
        self.assertIn(f"https://uploads.github.com/repos/shiyi-work/bot-dingyue/releases/123/assets?name={PACKAGE}", command)
        self.assertIn("Content-Type: application/octet-stream", command)
        self.assertEqual(command[-1], str(Path(PACKAGE).absolute()))


class ReleaseWorkflowTests(unittest.TestCase):
    def test_publish_receives_the_producer_key_version_and_digest(self):
        github = Path(__file__).resolve().parents[1] / ".github"
        action = (github / "actions/s3-artifact/action.yml").read_text()
        ci = (github / "workflows/ci.yml").read_text()
        publish = (github / "workflows/fuwu-release.yml").read_text().split("\n  publish:\n")[1]
        for output, field, arg in (("artifact-id", "artifact_key", "artifact-ids"),
                                   ("artifact-version-id", "artifact_version_id", "artifact-version-id"),
                                   ("artifact-sha256", "artifact_sha256", "expected-sha256")):
            self.assertIn("value: ${{ steps.transfer.outputs." + output + " }}", action)
            self.assertIn(field + ": ${{ steps.archive.outputs." + output + " }}", ci)
            self.assertIn("value: ${{ jobs.release-frontend.outputs." + field + " }}", ci)
            self.assertIn(arg + ": ${{ needs.validate.outputs." + field + " }}", publish)

    def test_release_context_is_checked_before_oidc_and_used_for_both_steps(self):
        github = Path(__file__).resolve().parents[1] / ".github"
        action = (github / "actions/s3-artifact/action.yml").read_text()
        before, after = action.split("    - uses: aws-actions/configure-aws-credentials@")
        self.assertIn('"$GITHUB_ACTION_PATH/transfer.py" --preflight', before)
        self.assertIn('[[ "$POLICY_READY" == true ]]', before)
        self.assertIn("inline-session-policy: ${{ steps.scope.outputs.session-policy }}", after)
        self.assertIn("output-env-credentials: false", after)
        self.assertIn("AWS_IGNORE_CONFIGURED_ENDPOINT_URLS: 'true'", after)
        for field, arg in (
            ("OP", "operation"), ("BUCKET", "bucket"), ("REGION", "region"),
            ("VERSION", "release-version"), ("ID", "artifact-ids"),
            ("VERSION_ID", "artifact-version-id"), ("SHA256", "expected-sha256"),
        ):
            binding = "ARTIFACT_" + field + ": ${{ inputs." + arg + " }}"
            self.assertIn(binding, before)
            self.assertIn(binding, after)

        for name, verb, version in (("ci", "upload", "release_version"), ("fuwu-release", "download", "version")):
            workflow = (github / "workflows" / (name + ".yml")).read_text()
            step = workflow.split("uses: ./.github/actions/s3-artifact\n")[1].split("\n\n")[0]
            self.assertIn("operation: " + verb, step)
            self.assertIn("release-version: ${{ inputs." + version + " }}", step)
            self.assertIn("region: ${{ vars.S3_ARTIFACT_REGION }}", step)
            self.assertNotIn("secrets: inherit", workflow)
            for arg, suffix in (("bucket", "BUCKET"), ("role-arn", "ROLE_ARN")):
                key = "S3_ARTIFACT_" + suffix
                self.assertNotIn("vars." + key, workflow)
                self.assertIn(arg + ": ${{ secrets." + key + " }}", step)
                if name == "ci":
                    self.assertIn(key + ":\n        required: true", workflow)
                else:
                    self.assertIn(key + ": ${{ secrets." + key + " }}", workflow)

    def test_action_declares_required_role_arn_and_uses_it_for_oidc(self):
        action = (Path(__file__).resolve().parents[1] / ".github/actions/s3-artifact/action.yml").read_text()
        inputs = action.split("\ninputs:\n", 1)[1].split("\noutputs:\n", 1)[0]
        self.assertEqual(inputs.count("  role-arn:\n"), 1)
        self.assertRegex(inputs, r"(?m)^  role-arn:\n    description: .+\n    required: true$")
        self.assertIn("ROLE: ${{ inputs.role-arn }}", action)
        self.assertIn("role-to-assume: ${{ inputs.role-arn }}", action)

    def test_missing_release_outputs_fail_before_checkout_or_download(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/fuwu-release.yml").read_text()
        first = workflow.split("\n  publish:\n", 1)[1].split("    steps:\n", 1)[1].split("\n      - ", 1)[0]
        script = textwrap.dedent(first.split("        run: |\n", 1)[1])
        valid = {"KEY": "example", "VERSION_ID": "original", "DIGEST": "a" * 64}
        for override in ({}, {"KEY": ""}, {"VERSION_ID": ""}, {"VERSION_ID": "null"}, {"DIGEST": ""}, {"DIGEST": "bad"}):
            with self.subTest(override=override):
                result = subprocess.run(["bash", "-c", script], env={**valid, **override}, capture_output=True)
                self.assertEqual(result.returncode == 0, not override)

    def test_oidc_is_only_available_to_the_main_release_job(self):
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
        ci = (workflows / "ci.yml").read_text()
        ordinary, release = ci.split("\n  release-frontend:\n")
        self.assertNotIn("id-token:", ordinary)
        self.assertIn("steps: &frontend_steps", ordinary)
        self.assertIn("if: github.job == 'release-frontend'\n        uses: ./.github/actions/s3-artifact", ordinary)
        self.assertIn("steps: *frontend_steps", release)
        self.assertIn("needs: [backend, mysql]", release)
        self.assertEqual(ci.count("id-token: write"), 1)
        gate = release.split("    if: >-\n", 1)[1].split("    permissions:", 1)[0]
        database_gate, release_gate = " ".join(gate.split()).split("inputs.release_version", 1)
        self.assertEqual(database_gate, "needs.backend.result == 'success' && needs.mysql.result == 'success' && ")
        self.assertEqual("inputs.release_version" + release_gate, (
            "inputs.release_version != '' && github.event_name == 'workflow_dispatch' && "
            "github.repository == 'shiyi-work/bot-dingyue' && github.ref == 'refs/heads/main' && "
            "github.workflow_ref == 'shiyi-work/bot-dingyue/.github/workflows/fuwu-release.yml@refs/heads/main'"
        ))
        caller = (workflows / "fuwu-release.yml").read_text()
        self.assertIn("release_version: ${{ inputs.version }}", caller)
        self.assertIn("needs: validate", caller)
        self.assertIn("operation: download", caller)
        self.assertIn("if: ${{ !inputs.release_version }}", ordinary)
        validate, publish = caller.split("\n  publish:\n")
        caller_gate = validate.split("    if: >-\n", 1)[1].split("    uses:", 1)[0]
        publish_gate = publish.split("    if: >-\n", 1)[1].split("    runs-on:", 1)[0]
        self.assertEqual(" ".join(caller_gate.split()), "inputs.version" + release_gate)
        self.assertEqual(" ".join(publish_gate.split()), "needs.validate.result == 'success' && inputs.version" + release_gate)
        self.assertEqual(caller.count("id-token: write"), 2)
        self.assertIn("id-token: write", validate)
        self.assertIn("id-token: write", publish)


if __name__ == "__main__":
    unittest.main()
