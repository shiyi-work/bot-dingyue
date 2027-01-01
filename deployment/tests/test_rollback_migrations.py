import json
import os
import sys
import tomllib
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess, run
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from bot_deploy.migrations import main as migration_check
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from . import docker_smoke
from .migration_fixtures import bot_graph_before, migrate_bot_schema, use_0057_history


@skipUnless(connection.vendor == "sqlite", "托管版本切换仅支持 SQLite。")
class RollbackMigrationTests(TestCase):
    def test_plan_is_read_only_and_distinguishes_a_pending_forward_migration(self):
        recorder = MigrationRecorder(connection)
        with patch.dict(os.environ, SQLITE_NAME=str(connection.settings_dict["NAME"])):
            self.assertEqual(migration_check("plan"), 0)
            # 只移除没有下游依赖的迁移，避免未来新增迁移将该样本变成历史不一致。
            graph = MigrationExecutor(connection).loader.graph
            leaf = next(
                key for key, node in graph.node_map.items()
                if not node.children and not getattr(graph.nodes[key], "bot_online", False)
            )
            recorder.record_unapplied(*leaf)
            before = recorder.applied_migrations()
            changes = connection.connection.total_changes
            self.assertEqual(migration_check("plan"), 3)
            self.assertEqual(migration_check("plan"), 3)
            self.assertEqual(migration_check("online"), 3)
            self.assertEqual(migration_check("rollback-plan"), 2)
            self.assertEqual(migration_check("upgrade"), 0)
            self.assertEqual(migration_check("rollback"), 2)
            self.assertEqual(connection.connection.total_changes, changes)
            self.assertEqual(recorder.applied_migrations(), before)

    def test_plan_rejects_an_applied_migration_with_a_missing_parent(self):
        MigrationRecorder(connection).record_unapplied("botcore", "0053_bark_setup_drafts")
        with patch.dict(os.environ, SQLITE_NAME=str(connection.settings_dict["NAME"])):
            self.assertEqual(migration_check("plan"), 2)

    def test_plan_rejects_backwards_steps_before_reporting_pending_migrations(self):
        with (
            patch.dict(os.environ, SQLITE_NAME=str(connection.settings_dict["NAME"])),
            patch.object(MigrationExecutor, "migration_plan", return_value=[(object(), False), (object(), True)]),
        ):
            self.assertEqual(migration_check("plan"), 2)

    def test_plan_command_does_not_create_a_database_or_apply_schema(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "plan with spaces.sqlite3"
            root = Path(__file__).resolve().parents[2]
            env = {
                **os.environ, "SQLITE_NAME": str(database),
                "PYTHONPATH": os.pathsep.join((str(root / "deployment"), os.getenv("PYTHONPATH", ""))),
                "DATABASE_URL": "", "PYTHON_DOTENV_DISABLED": "1", "ENABLE_TELEGRAM_NETWORK": "0",
                "ENABLE_TELEGRAM_ACCOUNT_NETWORK": "0", "ENABLE_BARK_NETWORK": "0", "ENABLE_TRON_NETWORK": "0",
            }
            command = [sys.executable, "-m", "bot_deploy.migrations", "plan"]
            self.assertEqual(run(command, cwd=root, env=env, timeout=30).returncode, 1)
            self.assertFalse(database.exists())
            database.touch()
            self.assertEqual(run(command, cwd=root, env=env, timeout=30).returncode, 3)
            self.assertEqual(database.read_bytes(), b"")

    def test_rollback_requires_all_applied_bot_migrations(self):
        use_0057_history(self)
        with patch.dict(os.environ, SQLITE_NAME=str(connection.settings_dict["NAME"])):
            self.assertEqual(migration_check("rollback"), 0)
            for missing_from in ("0026", "0028", "0029", "0030", "0031", "0032", "0033",
                                 "0034", "0035", "0036", "0037", "0038", "0039", "0040", "0041", "0042", "0043",
                                 "0044", "0045", "0046", "0047", "0048", "0049", "0050", "0051", "0052",
                                 "0053", "0054", "0055", "0056", "0057"):
                with self.subTest(missing_from=missing_from), bot_graph_before(missing_from):
                    self.assertEqual(migration_check("rollback"), 2)
                    self.assertEqual(migration_check("plan"), 2)
                    self.assertEqual(migration_check("online"), 2)
                    self.assertEqual(migration_check("rollback-plan"), 0 if missing_from >= "0055" else 2)
            self.assertEqual(migration_check("rollback"), 0)


@skipUnless(connection.vendor == "sqlite", "托管版本切换仅支持 SQLite。")
class MaintenanceMigrationTests(TransactionTestCase):
    def test_single_article_reading_requires_maintenance_and_blocks_legacy_rollback(self):
        self.enterContext(patch.dict(os.environ, SQLITE_NAME=str(connection.settings_dict["NAME"])))
        migrate_bot_schema(self, "0073_reading_identity_and_grant_receipts")
        for migration, next_number in (
            ("0074_reading_share_access", "0075"),
            ("0075_reading_direct_share", "0076"),
            ("0076_reading_inline_publication", "0077"),
        ):
            with self.subTest(migration=migration):
                with bot_graph_before(next_number):
                    before = connection.connection.total_changes
                    self.assertEqual(migration_check("plan"), 3)
                    self.assertEqual(migration_check("online"), 3)
                    self.assertEqual(connection.connection.total_changes, before)
                    MigrationExecutor(connection).migrate([("botcore", migration)])
                    self.assertEqual(migration_check("plan"), 0)
                    self.assertEqual(migration_check("rollback-plan"), 0)
                # 即使尚未发布文章或发奖，也不能直接切换到缺少已应用迁移的版本。
                with bot_graph_before(migration[:4]):
                    before = connection.connection.total_changes
                    self.assertEqual(migration_check("rollback-plan"), 2)
                    self.assertEqual(migration_check("rollback"), 2)
                    self.assertEqual(connection.connection.total_changes, before)

    def test_subscription_platform_requires_maintenance_and_prevents_online_rollback(self):
        self.enterContext(patch.dict(os.environ, SQLITE_NAME=str(connection.settings_dict["NAME"])))
        migrate_bot_schema(self, "0063_alter_operationlog_resource")
        with bot_graph_before("0065"):
            before = connection.connection.total_changes
            self.assertEqual(migration_check("plan"), 3)
            self.assertEqual(migration_check("online"), 3)
            self.assertEqual(connection.connection.total_changes, before)
            MigrationExecutor(connection).migrate([("botcore", "0064_subscription_platform")])
            self.assertEqual(migration_check("plan"), 0)
        # 即使尚未开售，旧托管程序也不得绕过迁移图和人工回退保护。
        with bot_graph_before("0064"):
            before = connection.connection.total_changes
            self.assertEqual(migration_check("rollback-plan"), 2)
            self.assertEqual(migration_check("rollback"), 2)
            self.assertEqual(connection.connection.total_changes, before)

    def test_each_maintenance_migration_prevents_legacy_rollback(self):
        self.enterContext(patch.dict(os.environ, SQLITE_NAME=str(connection.settings_dict["NAME"])))
        migrate_bot_schema(self, "0057_single_recipient")

        for migration, next_number in (
            ("0058_shop_cdks", "0059"),
            ("0059_shop_balance_adjustments", "0060"),
            ("0060_network_controls", "0061"),
        ):
            with self.subTest(migration=migration):
                # 单独验证每步的维护要求，避免后续迁移掩盖前一步意外放行。
                with bot_graph_before(next_number):
                    before = connection.connection.total_changes
                    self.assertEqual(migration_check("plan"), 3)
                    self.assertEqual(migration_check("online"), 3)
                    self.assertEqual(connection.connection.total_changes, before)
                    MigrationExecutor(connection).migrate([("botcore", migration)])
                    self.assertEqual(migration_check("plan"), 0)
                    self.assertEqual(migration_check("rollback-plan"), 0)
                before = connection.connection.total_changes
                for missing_from in sorted({"0055", "0058", migration[:4]}):
                    with self.subTest(missing_from=missing_from), bot_graph_before(missing_from):
                        self.assertEqual(migration_check("rollback-plan"), 2)
                        self.assertEqual(migration_check("rollback"), 2)
                self.assertEqual(connection.connection.total_changes, before)


class SmokeScenarioTests(SimpleTestCase):
    def test_candidate_matches_project_and_local_package_in_lockfile(self):
        root = docker_smoke.ROOT
        project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
        packages = tomllib.loads((root / "uv.lock").read_text())["package"]
        self.assertEqual(project["version"], docker_smoke.CURRENT.candidate)
        self.assertEqual(
            [entry["version"] for entry in packages if entry["name"] == project["name"]],
            [docker_smoke.CURRENT.candidate],
        )

    def test_first_baseline_only_uses_the_initial_commit_of_complete_history(self):
        with (
            patch.object(docker_smoke.subprocess, "check_output", side_effect=[
                "true", "false", "a" * 40 + "\n" + "b" * 40, "false", "a" * 40,
            ]),
            patch.object(docker_smoke, "candidate_release") as synthetic,
        ):
            args = Path("tmp"), Path("fixture"), Path("dist"), "0.0.0"
            with self.assertRaisesMessage(RuntimeError, "完整的 Git 历史"):
                docker_smoke.tagged_release(*args)
            with self.assertRaisesMessage(RuntimeError, "唯一的冒烟基线"):
                docker_smoke.tagged_release(*args)
            synthetic.assert_not_called()
            docker_smoke.tagged_release(*args)
            synthetic.assert_called_once_with(*args, revision="a" * 40)

    def test_candidate_must_match_the_committed_version(self):
        with (
            patch.object(docker_smoke.subprocess, "check_output", side_effect=[
                "a" * 40, '[project]\nversion = "1.3.0"',
            ]),
            patch.object(docker_smoke, "candidate_release") as synthetic,
            self.assertRaisesMessage(RuntimeError, "与冒烟候选 0.4.0 不一致"),
        ):
            docker_smoke.smoke_candidate(Path("tmp"), Path("fixture"), Path("dist"), {})
        synthetic.assert_not_called()

    def browser_round_trip(self, matrix=docker_smoke.CURRENT, *, image=""):
        versions = []

        def release(temporary, fixture, dist, version, **options):
            (fixture / version).mkdir()
            return {"version": version, "revision": "a" * 40}

        def run(command, **options):
            self.assertNotIn("PRIVATE_NOTICE_SMTP_PASSWORD", options["env"])
            self.assertNotIn("TRON_PENDING_API_KEY", options["env"])
            self.assertEqual(options["env"]["ENABLE_PRIVATE_NOTICE_NETWORK"], "0")
            self.assertEqual(options["env"]["ENABLE_PRICE_888_NETWORK"], "0")
            self.assertEqual(options["env"]["ENABLE_AWS_LIGHTSAIL_NETWORK"], "0")
            if "up" in command:
                self.assertEqual("--build" in command, not bool(image))
                if image:
                    self.assertIn("--no-build", command)
                    self.assertEqual(command[command.index("--pull") + 1], "never")
                    override = json.loads(Path(command[command.index("up") - 1]).read_text())
                    self.assertEqual(override["services"]["bot"]["image"], image)
            if "down" in command:
                self.assertEqual("--rmi" in command, not bool(image))
                self.assertIn("--volumes", command)
            if "shell" in command and command[-2] == "-c":
                compile(command[-1], "<smoke-shell>", "exec")
            if command[0] == "node":
                original, target, scenario = command[-3:]
                self.assertEqual(options["env"]["BOT_SMOKE_REVIEW_BOT"], "7")
                self.assertEqual(options["env"]["BOT_SMOKE_REVIEW_ORDER"], "RCL42")
                versions.append((original, target, scenario))
                catalog = json.loads((fixture_root / "versions.json").read_text())
                self.assertEqual(catalog["project"], "bot-dingyue")
                available = [row["version"] for row in catalog["versions"]]
                self.assertIn(original, available)
                self.assertIn(target, available)
                if scenario != "incompatible":
                    self.assertEqual(available[0], target)
            return CompletedProcess(command, 0, stdout="7 42\n")

        def candidate(temporary, fixture, dist, env, expected):
            nonlocal fixture_root
            fixture_root = fixture
            self.assertEqual(expected, matrix.candidate)
            return release(temporary, fixture, dist, expected)

        fixture_root = None
        with (
            patch.dict(
                os.environ, ENABLE_PRIVATE_NOTICE_NETWORK="1", ENABLE_PRICE_888_NETWORK="1",
                ENABLE_AWS_LIGHTSAIL_NETWORK="1", PRIVATE_NOTICE_SMTP_PASSWORD="fixture",
                TRON_PENDING_API_KEY="fixture",
            ),
            patch.object(docker_smoke, "tagged_release", release),
            patch.object(docker_smoke, "candidate_release", release),
            patch.object(docker_smoke, "smoke_candidate", candidate),
            patch.object(docker_smoke, "wait_for_version"),
            patch.object(docker_smoke.subprocess, "run", run),
            redirect_stdout(StringIO()),
        ):
            docker_smoke.smoke(2002, Path("dist"), "", matrix=matrix, image=image)
        return versions

    def test_candidate_browser_round_trip_stays_on_the_new_schema(self):
        self.assertEqual(self.browser_round_trip(image="smoke:local"), [
            ("0.0.0", "0.4.0", "upgrade"),
            ("0.4.0", "0.4.1", "switch"),
            ("0.4.0", "0.0.0", "incompatible"),
            ("0.4.0", "0.4.2", "corrupt"),
            ("0.4.0", "0.4.3", "migration"),
        ])

    def test_historical_upgrade_and_rollback_matrices(self):
        original = self.browser_round_trip(docker_smoke.HISTORY_23)
        self.assertEqual(original[:2], [
            ("1.3.0", "2.3.0", "upgrade"),
            ("2.3.0", "2.3.1", "switch"),
        ])
        self.assertEqual(original[-2:], [
            ("2.3.0", "2.3.2", "corrupt"),
            ("2.3.0", "2.3.3", "migration"),
        ])
        versions = self.browser_round_trip(docker_smoke.HISTORY_25)
        self.assertEqual(original[2:-2], [
            ("2.3.0", target, "incompatible")
            for _, target, scenario in versions if scenario == "incompatible" and target < "2.3.0"
        ])
        self.assertEqual(versions, [
            ("1.3.0", "2.5.0", "upgrade"),
            ("2.5.0", "2.5.1", "switch"),
            ("2.5.0", "1.3.0", "incompatible"),
            ("2.5.0", "2.4.0", "incompatible"),
            ("2.5.0", "2.3.0", "incompatible"),
            ("2.5.0", "2.2.0", "incompatible"),
            ("2.5.0", "2.1.0", "incompatible"),
            ("2.5.0", "2.0.0", "incompatible"),
            ("2.5.0", "1.9.0", "incompatible"),
            ("2.5.0", "1.8.0", "incompatible"),
            ("2.5.0", "1.7.0", "incompatible"),
            ("2.5.0", "1.6.0", "incompatible"),
            ("2.5.0", "1.5.1", "incompatible"),
            ("2.5.0", "1.5.0", "incompatible"),
            ("2.5.0", "1.4.0", "incompatible"),
            ("2.5.0", "1.2.0", "incompatible"),
            ("2.5.0", "1.1.0", "incompatible"),
            ("2.5.0", "1.0.2", "incompatible"),
            ("2.5.0", "1.0.0", "incompatible"),
            ("2.5.0", "0.8.1", "incompatible"),
            ("2.5.0", "2.5.2", "corrupt"),
            ("2.5.0", "2.5.3", "migration"),
        ])
