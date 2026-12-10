import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from unittest import mock


MODULE_PATH = pathlib.Path(__file__).parents[1] / "src" / "quotaforge.py"
SPEC = importlib.util.spec_from_file_location("quotaforge", MODULE_PATH)
quotaforge = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
sys.modules[SPEC.name] = quotaforge
SPEC.loader.exec_module(quotaforge)


class ConfigTests(unittest.TestCase):
    def test_malformed_notifications_fail_before_cycle_work(self):
        for notifications in (None, [], "disabled"):
            with self.subTest(notifications=notifications):
                config = {"notifications": notifications}
                with mock.patch.object(quotaforge, "load_config", return_value=config):
                    with mock.patch.object(quotaforge, "JsonLogger") as logger:
                        with self.assertRaisesRegex(
                            quotaforge.QuotaForgeError, "notifications must be an object"
                        ):
                            quotaforge.cycle(pathlib.Path("config.json"), False, False)
                logger.assert_not_called()

    def test_push_setting_requires_a_boolean(self):
        for behavior in (None, [], {"push": "false"}, {"push": 0}):
            with self.subTest(behavior=behavior):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "behavior.push"):
                    quotaforge.push_enabled({"behavior": behavior})

        self.assertTrue(quotaforge.push_enabled({}))
        self.assertFalse(quotaforge.push_enabled({"behavior": {"push": False}}))

    def test_invalid_utf8_config_reports_a_quota_forge_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            config_path = pathlib.Path(temporary) / "config.json"
            config_path.write_bytes(b"\xff")

            with self.assertRaisesRegex(quotaforge.QuotaForgeError, "not valid UTF-8"):
                quotaforge.load_config(config_path)

    def test_unreadable_config_reports_a_quota_forge_error(self):
        config_path = pathlib.Path("config.json")
        with mock.patch.object(
            pathlib.Path, "read_text", side_effect=PermissionError("denied")
        ):
            with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Cannot read config"):
                quotaforge.load_config(config_path)

    def test_invalid_minimum_idle_does_not_disable_idle_guard(self):
        for value in (-1, "NaN", "Infinity", "invalid", None, False, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "minimumIdleMinutes"):
                    quotaforge.minimum_idle_minutes({"minimumIdleMinutes": value})

        self.assertEqual(quotaforge.minimum_idle_minutes({}), 20)
        self.assertEqual(quotaforge.minimum_idle_minutes({"minimumIdleMinutes": 0}), 0)

    def test_invalid_reset_threshold_cannot_open_short_window_early(self):
        for value in (-1, "NaN", "Infinity", "invalid", None, False, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "minutesBeforeReset"):
                    quotaforge.minutes_before_reset({"minutesBeforeReset": value})

        self.assertEqual(quotaforge.minutes_before_reset({}), 30)
        self.assertEqual(quotaforge.minutes_before_reset({"minutesBeforeReset": 0}), 0)

    def test_invalid_safety_buffer_cannot_extend_cycle_past_reset(self):
        for value in (-1, "NaN", "Infinity", "invalid", None, False, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "safetyBufferMinutes"):
                    quotaforge.safety_buffer_minutes({"safetyBufferMinutes": value})

        self.assertEqual(quotaforge.safety_buffer_minutes({}), 3)
        self.assertEqual(quotaforge.safety_buffer_minutes({"safetyBufferMinutes": 0}), 0)

    def test_invalid_pacing_headroom_cannot_raise_weekly_cap(self):
        for value in (-1, "NaN", "Infinity", "invalid", None, False, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "pacingHeadroomPercent"):
                    quotaforge.pacing_headroom_percent({"pacingHeadroomPercent": value})

        self.assertEqual(quotaforge.pacing_headroom_percent({}), 5)
        self.assertEqual(quotaforge.pacing_headroom_percent({"pacingHeadroomPercent": 0}), 0)

    def test_invalid_bootstrap_allowance_cannot_raise_weekly_cap(self):
        for value in (-1, 101, "NaN", "Infinity", "invalid", None, False, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "bootstrapAllowancePercent"):
                    quotaforge.bootstrap_allowance_percent({"bootstrapAllowancePercent": value})

        self.assertEqual(quotaforge.bootstrap_allowance_percent({}), 3)
        self.assertEqual(quotaforge.bootstrap_allowance_percent({"bootstrapAllowancePercent": 0}), 0)

    def test_invalid_minimum_remaining_cannot_bypass_quota_guard(self):
        for value in (-1, 101, "NaN", "Infinity", "invalid", None, False, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "minimumRemainingPercent"):
                    quotaforge.minimum_remaining_percent({"minimumRemainingPercent": value})

        self.assertEqual(quotaforge.minimum_remaining_percent({}), 1)
        self.assertEqual(quotaforge.minimum_remaining_percent({"minimumRemainingPercent": 0}), 0)

    def test_invalid_target_usage_cannot_raise_quota_cap(self):
        for value in (-1, 101, "NaN", "Infinity", "invalid", None, False, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "targetUsedPercent"):
                    quotaforge.target_used_percent({"targetUsedPercent": value})

        self.assertEqual(quotaforge.target_used_percent({}), 99)
        self.assertEqual(quotaforge.target_used_percent({"targetUsedPercent": 100}), 100)

    def test_invalid_max_cycle_minutes_cannot_disable_deadline(self):
        for value in (-1, 0, "NaN", "Infinity", "invalid", None, False, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "maxCycleMinutes"):
                    quotaforge.max_cycle_minutes({"maxCycleMinutes": value})

        self.assertEqual(quotaforge.max_cycle_minutes({}), 25)
        self.assertEqual(quotaforge.max_cycle_minutes({"maxCycleMinutes": 0.5}), 0.5)

    def test_invalid_max_turns_cannot_silently_skip_cycle(self):
        for value in (-1, 0, 1.5, "invalid", None, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "maxTurnsPerCycle"):
                    quotaforge.max_turns_per_cycle({"maxTurnsPerCycle": value})

        self.assertEqual(quotaforge.max_turns_per_cycle({}), 1)
        self.assertEqual(quotaforge.max_turns_per_cycle({"maxTurnsPerCycle": 2}), 2)

    def test_invalid_final_drain_cannot_open_weekly_cap_early(self):
        for value in (-1, "NaN", "Infinity", "invalid", None, False, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "finalWeeklyDrainMinutes"):
                    quotaforge.final_weekly_drain_minutes({"finalWeeklyDrainMinutes": value})

        self.assertEqual(quotaforge.final_weekly_drain_minutes({}), 180)
        self.assertEqual(quotaforge.final_weekly_drain_minutes({"finalWeeklyDrainMinutes": 0}), 0)

    def test_weekly_window_threshold_cannot_select_a_short_window(self):
        for value in (-1, 0, 300, 8639, 8640.0, "8640", True, None):
            with self.subTest(value=value):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "weeklyWindowMinimumMinutes"):
                    quotaforge.weekly_window_minimum_minutes({"weeklyWindowMinimumMinutes": value})

        self.assertEqual(quotaforge.weekly_window_minimum_minutes({}), 8640)
        self.assertEqual(
            quotaforge.weekly_window_minimum_minutes({"weeklyWindowMinimumMinutes": 10080}),
            10080,
        )


class QuotaWindowTests(unittest.TestCase):
    def test_rejects_nonpositive_reset_timestamp(self):
        for resets_at in (0, -1):
            with self.subTest(resets_at=resets_at):
                payload = {
                    "rateLimits": {
                        "secondary": {
                            "usedPercent": 10,
                            "resetsAt": resets_at,
                            "windowDurationMins": 10080,
                        }
                    }
                }
                with mock.patch.object(quotaforge, "app_server_request", return_value=payload):
                    with self.assertRaisesRegex(quotaforge.QuotaForgeError, "invalid quota window timing"):
                        quotaforge.read_windows()


class CliTests(unittest.TestCase):
    def test_forced_dry_run_selects_repo_when_weekly_budget_is_exhausted(self):
        repo = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        other_repo = quotaforge.RepoSpec(
            "https://github.com/Owner/other.git", "Owner", "other", None
        )
        weekly = quotaforge.Window("codex:secondary", 99, int(time.time()) + 3600, 10080)
        plan = quotaforge.PacingPlan(
            weekly, None, 50, 45, False, False, False, "Weekly pacing cap reached."
        )
        with tempfile.TemporaryDirectory() as temporary:
            config_path = pathlib.Path(temporary) / "config.json"
            state_path = config_path.parent / "state.json"
            original_state = b'{"nextRepoIndex": 1, "lastRunAt": "earlier"}\n'
            state_path.write_bytes(original_state)
            with (
                mock.patch.object(quotaforge, "load_config", return_value={}),
                mock.patch.object(quotaforge, "enabled_repos", return_value=[other_repo, repo]),
                mock.patch.object(quotaforge, "codex_auth_mode", return_value="ChatGPT"),
                mock.patch.object(quotaforge, "codex_runtime_info", return_value=("codex", "1.0")),
                mock.patch.object(quotaforge, "read_windows", return_value=({}, [weekly])),
                mock.patch.object(quotaforge, "build_pacing_plan", return_value=plan),
                mock.patch.object(quotaforge, "improve_once", return_value={"dryRun": True}) as improve,
            ):
                self.assertEqual(quotaforge.cycle(config_path, force=True, dry_run=True), 0)
            self.assertEqual(state_path.read_bytes(), original_state)

        improve.assert_called_once()
        self.assertEqual(improve.call_args.args[1], repo)
        self.assertTrue(improve.call_args.args[-1])

    def test_status_reports_malformed_trigger_section(self):
        window = quotaforge.Window("codex:secondary", 10, 2_000_000_000, 10080)
        with (
            mock.patch.object(quotaforge, "codex_auth_mode", return_value="ChatGPT"),
            mock.patch.object(quotaforge, "codex_runtime_info", return_value=("codex", "1.0")),
            mock.patch.object(quotaforge, "read_windows", return_value=({}, [window])),
            mock.patch.object(quotaforge, "idle_minutes", return_value=30),
            mock.patch("builtins.print"),
        ):
            for trigger in (None, [], "invalid"):
                with self.subTest(trigger=trigger):
                    with self.assertRaisesRegex(quotaforge.QuotaForgeError, "trigger must be an object"):
                        quotaforge.status(pathlib.Path("config.json"), {"trigger": trigger})

    def test_status_uses_cycle_config_validation(self):
        window = quotaforge.Window("codex:secondary", 10, 2_000_000_000, 10080)
        with (
            mock.patch.object(quotaforge, "codex_auth_mode", return_value="ChatGPT"),
            mock.patch.object(quotaforge, "codex_runtime_info", return_value=("codex", "1.0")),
            mock.patch.object(quotaforge, "read_windows", return_value=({}, [window])),
            mock.patch.object(quotaforge, "idle_minutes", return_value=30),
            mock.patch("builtins.print"),
        ):
            for key, value in (
                ("targetUsedPercent", "invalid"),
                ("minimumRemainingPercent", 101),
                ("bootstrapAllowancePercent", "NaN"),
                ("finalWeeklyDrainMinutes", -1),
                ("minimumIdleMinutes", -1),
                ("safetyBufferMinutes", -1),
                ("maxCycleMinutes", 0),
                ("maxTurnsPerCycle", 0),
            ):
                with self.subTest(key=key):
                    with self.assertRaisesRegex(quotaforge.QuotaForgeError, key):
                        quotaforge.status(pathlib.Path("config.json"), {"trigger": {key: value}})

    def test_explicit_empty_arguments_do_not_use_process_arguments(self):
        with mock.patch.object(sys, "argv", ["quotaforge.py", "--once"]):
            with mock.patch.object(quotaforge, "load_config", return_value={}):
                with mock.patch.object(quotaforge, "write_fatal_log"):
                    with mock.patch.object(quotaforge, "cycle") as cycle_mock:
                        with mock.patch.object(sys, "stderr", new_callable=io.StringIO):
                            self.assertEqual(quotaforge.main([]), 1)

        cycle_mock.assert_not_called()


class StateTests(unittest.TestCase):
    def test_invalid_utf8_state_is_reset(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_path = pathlib.Path(temporary) / "state.json"
            state_path.write_bytes(b"\xff")

            self.assertEqual(quotaforge.load_state(state_path), {})

    def test_invalid_repository_cursor_is_discarded(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_path = pathlib.Path(temporary) / "state.json"
            for index in (None, "invalid", 1.5, True, -1):
                with self.subTest(index=index):
                    state_path.write_text(
                        json.dumps({"nextRepoIndex": index, "lastRunAt": "previous"}),
                        encoding="utf-8",
                    )
                    self.assertEqual(
                        quotaforge.load_state(state_path), {"lastRunAt": "previous"}
                    )
            state_path.write_text('{"nextRepoIndex": 2}', encoding="utf-8")
            self.assertEqual(quotaforge.load_state(state_path), {"nextRepoIndex": 2})


class UrlTests(unittest.TestCase):
    def test_rejects_surrounding_whitespace_in_allowlist_url(self):
        for raw in (
            " https://github.com/Owner/repo",
            "https://github.com/Owner/repo ",
            "\u00a0https://github.com/Owner/repo",
        ):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Invalid GitHub URL"):
                    quotaforge.normalize_github_url(raw)

    def test_normalizes_exact_github_url(self):
        value = quotaforge.normalize_github_url("https://github.com/Owner/repo")
        self.assertEqual(value.url, "https://github.com/Owner/repo.git")
        self.assertEqual(value.slug, "Owner/repo")

    def test_rejects_credentials_and_non_github_hosts(self):
        bad = [
            "https://example.com/owner/repo",
            "https://user:secret@github.com/owner/repo",
            "git@github.com:owner/repo.git",
            "https://github.com/owner/repo/issues",
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(quotaforge.QuotaForgeError):
                quotaforge.normalize_github_url(value)

    def test_invalid_url_error_does_not_expose_url_secrets(self):
        for url in (
            "https://user:private-token@github.com/owner/repo",
            "https://github.com/owner/repo?token=private-token",
            "https://github.com/owner/repo#private-token",
            "https://github.com:private-token/owner/repo",
        ):
            with self.subTest(url=url), self.assertRaises(quotaforge.QuotaForgeError) as caught:
                quotaforge.normalize_github_url(url)
            self.assertNotIn("private-token", str(caught.exception))
            self.assertNotIn("private-token", "".join(traceback.format_exception(caught.exception)))

    def test_invalid_port_reports_a_quota_forge_error(self):
        with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Invalid GitHub URL"):
            quotaforge.normalize_github_url("https://github.com:invalid/owner/repo")

    def test_rejects_explicit_zero_port(self):
        with self.assertRaisesRegex(quotaforge.QuotaForgeError, "ports"):
            quotaforge.normalize_github_url("https://github.com:0/owner/repo")

    def test_rejects_empty_authority_components(self):
        for value in (
            "https://@github.com/owner/repo",
            "https://github.com:/owner/repo",
        ):
            with self.subTest(value=value), self.assertRaises(quotaforge.QuotaForgeError):
                quotaforge.normalize_github_url(value)

    def test_rejects_extra_path_slashes(self):
        bad = [
            "https://github.com//owner/repo",
            "https://github.com/owner/repo/",
            "https://github.com/owner/repo.git/",
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(quotaforge.QuotaForgeError):
                quotaforge.normalize_github_url(value)

    def test_rejects_url_control_characters(self):
        for value in (
            "\x00https://github.com/owner/repo",
            "\x1fhttps://github.com/owner/repo",
            "https://github.com/own\ter/repo",
            "https://github.com/owner/re\npo",
            "https://github.com/owner/re\rpo",
            "https://github.com/owner/repo\x7f",
        ):
            with self.subTest(value=value), self.assertRaises(quotaforge.QuotaForgeError):
                quotaforge.normalize_github_url(value)

    def test_rejects_dot_path_components(self):
        for value in [
            "https://github.com/./repo",
            "https://github.com/../repo",
            "https://github.com/owner/.",
            "https://github.com/owner/..",
        ]:
            with self.subTest(value=value), self.assertRaises(quotaforge.QuotaForgeError):
                quotaforge.normalize_github_url(value)


class BranchConfigTests(unittest.TestCase):
    def test_rejects_non_list_whitelist(self):
        for whitelist in (None, "https://github.com/Owner/repo", {}):
            with self.subTest(whitelist=whitelist):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "whitelist must be a list"):
                    quotaforge.enabled_repos({"whitelist": whitelist})

    def test_only_boolean_true_enables_a_repository(self):
        for enabled in ("false", "true", 1, None, False):
            with self.subTest(enabled=enabled):
                config = {
                    "whitelist": [{"url": "https://github.com/Owner/repo", "enabled": enabled}]
                }
                self.assertEqual(quotaforge.enabled_repos(config), [])

        config = {"whitelist": [{"url": "https://github.com/Owner/repo", "enabled": True}]}
        self.assertEqual(len(quotaforge.enabled_repos(config)), 1)

    def test_rejects_duplicate_enabled_repository_even_with_another_branch(self):
        config = {
            "whitelist": [
                {"url": "https://github.com/Owner/repo", "enabled": True},
                {
                    "url": "https://github.com/owner/REPO.git",
                    "enabled": True,
                    "branch": "feature/fix",
                },
            ]
        }
        with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Duplicate enabled repository"):
            quotaforge.enabled_repos(config)

    def test_rejects_branch_that_git_would_parse_as_an_option(self):
        config = {
            "whitelist": [
                {"url": "https://github.com/Owner/repo", "enabled": True, "branch": "--help"}
            ]
        }
        with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Unsafe branch name"):
            quotaforge.enabled_repos(config)

    def test_rejects_empty_or_non_string_branch(self):
        for branch in ("", False, True, 0, 1, []):
            with self.subTest(branch=branch):
                config = {
                    "whitelist": [
                        {"url": "https://github.com/Owner/repo", "enabled": True, "branch": branch}
                    ]
                }
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Unsafe branch name"):
                    quotaforge.enabled_repos(config)

    def test_rejects_branch_name_that_git_refuses(self):
        for branch in ("feature..bad", "feature.lock", "feature/"):
            with self.subTest(branch=branch):
                config = {
                    "whitelist": [
                        {"url": "https://github.com/Owner/repo", "enabled": True, "branch": branch}
                    ]
                }
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Unsafe branch name"):
                    quotaforge.enabled_repos(config)

    def test_accepts_valid_nested_branch_name(self):
        config = {
            "whitelist": [
                {"url": "https://github.com/Owner/repo", "enabled": True, "branch": "feature/fix"}
            ]
        }
        self.assertEqual(quotaforge.enabled_repos(config)[0].branch, "feature/fix")


class WindowTests(unittest.TestCase):
    def test_incomplete_window_is_not_hidden_by_valid_weekly_window(self):
        weekly = {
            "usedPercent": 10,
            "resetsAt": 2_000_000_000,
            "windowDurationMins": 10080,
        }
        for incomplete in ({"resetsAt": 2_000_000_000}, {"usedPercent": 10}):
            with self.subTest(incomplete=incomplete):
                payload = {
                    "rateLimitsByLimitId": {
                        "codex": {"primary": incomplete, "secondary": weekly}
                    }
                }
                with mock.patch.object(quotaforge, "app_server_request", return_value=payload):
                    with self.assertRaisesRegex(quotaforge.QuotaForgeError, "incomplete quota window"):
                        quotaforge.read_windows()

    def test_rejects_non_object_quota_limits(self):
        weekly = {
            "usedPercent": 10,
            "resetsAt": 2_000_000_000,
            "windowDurationMins": 10080,
        }
        for malformed in ([], ["unexpected"]):
            with self.subTest(malformed=malformed):
                payload = {
                    "rateLimitsByLimitId": malformed,
                    "rateLimits": {"secondary": weekly},
                }
                with mock.patch.object(quotaforge, "app_server_request", return_value=payload):
                    with self.assertRaisesRegex(quotaforge.QuotaForgeError, "invalid quota limits"):
                        quotaforge.read_windows()

    def test_malformed_limit_or_bucket_is_not_hidden_by_valid_weekly_window(self):
        weekly = {
            "usedPercent": 10,
            "resetsAt": 2_000_000_000,
            "windowDurationMins": 10080,
        }
        for malformed, message in (
            ({"other": []}, "invalid quota limits"),
            ({"codex": {"primary": [], "secondary": weekly}}, "invalid quota window"),
        ):
            with self.subTest(malformed=malformed):
                limits = {"codex": {"secondary": weekly}, **malformed}
                payload = {"rateLimitsByLimitId": limits}
                with mock.patch.object(quotaforge, "app_server_request", return_value=payload):
                    with self.assertRaisesRegex(quotaforge.QuotaForgeError, message):
                        quotaforge.read_windows()

    def test_rejects_malformed_quota_window_timing(self):
        for field, invalid in (
            ("resetsAt", "not-a-timestamp"),
            ("resetsAt", float("inf")),
            ("resetsAt", 2_000_000_000.5),
            ("resetsAt", 10**20),
            ("resetsAt", True),
            ("windowDurationMins", "not-a-duration"),
            ("windowDurationMins", 300.5),
            ("windowDurationMins", True),
            ("windowDurationMins", 0),
            ("windowDurationMins", -1),
        ):
            with self.subTest(field=field, invalid=invalid):
                window = {
                    "usedPercent": 10,
                    "resetsAt": 2_000_000_000,
                    "windowDurationMins": 300,
                }
                window[field] = invalid
                payload = {"rateLimitsByLimitId": {"codex": {"primary": window}}}
                with mock.patch.object(quotaforge, "app_server_request", return_value=payload):
                    with self.assertRaisesRegex(
                        quotaforge.QuotaForgeError, "invalid quota window timing"
                    ):
                        quotaforge.read_windows()

    def test_rejects_invalid_quota_usage_before_pacing(self):
        for used_percent in (-1, 101, "NaN", "Infinity", True, False):
            with self.subTest(used_percent=used_percent):
                payload = {
                    "rateLimitsByLimitId": {
                        "codex": {
                            "primary": {
                                "usedPercent": used_percent,
                                "resetsAt": 2_000_000_000,
                                "windowDurationMins": 300,
                            }
                        }
                    }
                }
                with mock.patch.object(quotaforge, "app_server_request", return_value=payload):
                    with self.assertRaisesRegex(
                        quotaforge.QuotaForgeError, "invalid quota usage percentage"
                    ):
                        quotaforge.read_windows()

    def plan(self, windows, now):
        return quotaforge.build_pacing_plan(
            windows,
            minutes_before_short_reset=30,
            target_used=99,
            minimum_remaining=1,
            pacing_headroom=5,
            bootstrap_allowance=3,
            final_drain_minutes=180,
            minimum_weekly_duration=8640,
            now=now,
        )

    def test_allows_catchup_near_short_reset_below_weekly_pace(self):
        now = 2_000_000_000
        windows = [
            quotaforge.Window("codex:secondary", 5, int(now + 6 * 86400), 10080),
            quotaforge.Window("codex:primary", 50, int(now + 10 * 60), 300),
        ]
        plan = self.plan(windows, now)
        self.assertTrue(plan.eligible)
        self.assertAlmostEqual(plan.weekly_progress_percent, 100 / 7, places=1)
        self.assertAlmostEqual(plan.weekly_cap_percent, 99 / 7 - 5, places=1)

    def test_blocks_automation_when_weekly_usage_is_ahead_of_pace(self):
        now = 2_000_000_000
        windows = [
            quotaforge.Window("codex:secondary", 12, int(now + 6 * 86400), 10080),
            quotaforge.Window("codex:primary", 2, int(now + 10 * 60), 300),
        ]
        plan = self.plan(windows, now)
        self.assertFalse(plan.budget_available)
        self.assertFalse(plan.eligible)

    def test_bootstrap_allows_first_expiring_window_to_anchor_week(self):
        now = 2_000_000_000
        windows = [
            quotaforge.Window("codex:secondary", 0, int(now + 10080 * 60), 10080),
            quotaforge.Window("codex:primary", 0, int(now + 10 * 60), 300),
        ]
        plan = self.plan(windows, now)
        self.assertEqual(plan.weekly_progress_percent, 0)
        self.assertEqual(plan.weekly_cap_percent, 3)
        self.assertTrue(plan.budget_available)
        self.assertTrue(plan.eligible)

    def test_bootstrap_still_waits_until_short_window_is_expiring(self):
        now = 2_000_000_000
        windows = [
            quotaforge.Window("codex:secondary", 0, int(now + 10080 * 60), 10080),
            quotaforge.Window("codex:primary", 0, int(now + 60 * 60), 300),
        ]
        plan = self.plan(windows, now)
        self.assertTrue(plan.budget_available)
        self.assertFalse(plan.eligible)

    def test_short_window_at_target_is_not_eligible(self):
        now = 2_000_000_000
        windows = [
            quotaforge.Window("codex:secondary", 0, int(now + 6 * 86400), 10080),
            quotaforge.Window("codex:primary", 99, int(now + 10 * 60), 300),
        ]
        plan = self.plan(windows, now)
        self.assertTrue(plan.budget_available)
        self.assertIsNone(plan.short)
        self.assertFalse(plan.eligible)

    def test_final_weekly_drain_does_not_require_short_reset(self):
        now = 2_000_000_000
        windows = [
            quotaforge.Window("codex:secondary", 90, int(now + 60 * 60), 10080),
            quotaforge.Window("codex:primary", 2, int(now + 240 * 60), 300),
        ]
        plan = self.plan(windows, now)
        self.assertTrue(plan.final_drain)
        self.assertTrue(plan.eligible)
        self.assertEqual(plan.weekly_cap_percent, 99)

    def test_fails_closed_without_weekly_window(self):
        now = time.time()
        with self.assertRaises(quotaforge.QuotaForgeError):
            self.plan([quotaforge.Window("codex:primary", 2, int(now + 600), 300)], now)


class SensitivePathTests(unittest.TestCase):
    def test_staging_rejects_files_changed_after_git_add(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = pathlib.Path(temporary)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            path = repo / "fix.py"
            path.write_text("first\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "--all"], check=True, capture_output=True)
            path.write_text("second\n", encoding="utf-8")

            with self.assertRaisesRegex(quotaforge.QuotaForgeError, "changed while staging"):
                quotaforge.changed_paths(repo, require_staged=True)

    def test_unstaged_sensitive_path_keeps_porcelain_status_prefix(self):
        status = subprocess.CompletedProcess([], 0, " M .env\0", "")
        with mock.patch.object(quotaforge, "command_path", return_value="git"):
            with mock.patch.object(quotaforge, "run", return_value=status):
                paths = quotaforge.changed_paths(pathlib.Path("repo"))

        self.assertEqual(paths, [".env"])
        self.assertIsNotNone(quotaforge.SENSITIVE_NAMES.search(paths[0]))

    def test_rename_checks_sensitive_source_path(self):
        status = "R  public.txt\0.env\0?? ordinary.py\0"
        with mock.patch.object(quotaforge, "git", return_value=status):
            paths = quotaforge.changed_paths(pathlib.Path("repo"))

        self.assertEqual(paths, ["public.txt", ".env", "ordinary.py"])
        self.assertTrue(any(quotaforge.SENSITIVE_NAMES.search(path) for path in paths))

    def test_blocks_sensitive_paths(self):
        for value in [
            ".env", ".env.local", ".env-prod", ".env_test", ".env/settings",
            ".envrc", ".envrc.local", ".envrc-dev", ".envrc_test",
            "production.env", "services/api.env.local", "staging.env-prod",
            "nested/.envrc", "keys/private.pem", "keys/signing.p8",
            "auth.json", "secrets/token.txt", "credentials/profile.json",
            "secret_key.txt", "nested/secrets-prod.json", "credentials_prod.json",
            "nested/credential-backup.json",
            ".npmrc", "packages/client/.npmrc", ".netrc", "nested/.netrc",
            ".pypirc", "nested/.pypirc",
            ".git-credentials", "nested/.git-credentials",
            ".aws/config", "nested/.aws/config",
            ".ssh/config", "nested/.ssh/known_hosts",
            ".ssh/id_rsa", ".ssh/id_dsa", ".ssh/id_ecdsa", ".ssh/id_ed25519",
        ]:
            with self.subTest(value=value):
                self.assertIsNotNone(quotaforge.SENSITIVE_NAMES.search(value))

    def test_allows_normal_source_paths(self):
        self.assertIsNone(quotaforge.SENSITIVE_NAMES.search("src/config.py"))

    def test_finds_sensitive_file_inside_untracked_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = pathlib.Path(temporary)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            nested = repo / "new-folder" / ".env"
            nested.parent.mkdir()
            nested.write_text("placeholder\n", encoding="utf-8")
            (nested.parent / ".pypirc").write_text("placeholder\n", encoding="utf-8")

            paths = quotaforge.changed_paths(repo)

        self.assertIn("new-folder/.env", paths)
        self.assertIn("new-folder/.pypirc", paths)
        self.assertTrue(any(quotaforge.SENSITIVE_NAMES.search(path) for path in paths))


class ManagedCheckoutTests(unittest.TestCase):
    def test_rejects_gitdir_file_before_running_git_commands(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = pathlib.Path(temporary)
            repo = data_dir / "repos" / "Owner" / "repo"
            repo.mkdir(parents=True)
            (repo / ".git").write_text("gitdir: ../../other-repo/.git\n", encoding="utf-8")

            with mock.patch.object(quotaforge, "git") as git_mock:
                with self.assertRaisesRegex(
                    quotaforge.QuotaForgeError, "not an independent Git checkout"
                ):
                    quotaforge.managed_checkout(data_dir, spec, mock.Mock())

        git_mock.assert_not_called()

    def test_rejects_clean_branch_with_local_commits_ahead_of_origin(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = pathlib.Path(temporary)
            repo = data_dir / "repos" / "Owner" / "repo"
            (repo / ".git").mkdir(parents=True)

            def fake_git(_repo, *args, **_kwargs):
                if args in {
                    ("remote", "get-url", "origin"),
                    ("remote", "get-url", "--push", "--all", "origin"),
                }:
                    return spec.url
                if args == ("branch", "--show-current"):
                    return "main"
                if args == ("rev-parse", "HEAD"):
                    return "local-commit"
                if args == ("rev-parse", "refs/remotes/origin/main"):
                    return "remote-commit"
                return ""

            with mock.patch.object(quotaforge, "git", side_effect=fake_git):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "local commits"):
                    quotaforge.managed_checkout(data_dir, spec, mock.Mock())

    def test_update_uses_verified_origin_instead_of_configured_upstream(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = pathlib.Path(temporary)
            repo = data_dir / "repos" / "Owner" / "repo"
            (repo / ".git").mkdir(parents=True)

            def fake_git(_repo, *args, **_kwargs):
                if args in {
                    ("remote", "get-url", "origin"),
                    ("remote", "get-url", "--push", "--all", "origin"),
                }:
                    return spec.url
                if args == ("branch", "--show-current"):
                    return "main"
                return ""

            with mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock:
                self.assertEqual(
                    quotaforge.managed_checkout(data_dir, spec, mock.Mock()), repo
                )

        git_mock.assert_any_call(repo, "fetch", "--prune", "origin", timeout=300)
        git_mock.assert_any_call(
            repo, "merge", "--ff-only", "refs/remotes/origin/main", timeout=300
        )
        self.assertFalse(any(call.args[1] == "pull" for call in git_mock.call_args_list))

    def test_rejects_origin_with_different_push_url(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = pathlib.Path(temporary)
            repo = data_dir / "repos" / "Owner" / "repo"
            (repo / ".git").mkdir(parents=True)

            def fake_git(_repo, *args, **_kwargs):
                if args == ("remote", "get-url", "origin"):
                    return spec.url
                if args == ("remote", "get-url", "--push", "--all", "origin"):
                    return "https://github.com/Other/repo.git"
                self.fail(f"Unexpected Git command: {args}")

            with mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock:
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Push remote changed"):
                    quotaforge.managed_checkout(data_dir, spec, mock.Mock())

        self.assertFalse(any(call.args[1] == "fetch" for call in git_mock.call_args_list))

    def test_rejects_multiple_push_urls_before_fetch(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = pathlib.Path(temporary)
            repo = data_dir / "repos" / "Owner" / "repo"
            (repo / ".git").mkdir(parents=True)

            def fake_git(_repo, *args, **_kwargs):
                if args == ("remote", "get-url", "origin"):
                    return spec.url
                if args == ("remote", "get-url", "--push", "--all", "origin"):
                    return f"{spec.url}\nhttps://github.com/Other/repo.git"
                self.fail(f"Unexpected Git command: {args}")

            with mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock:
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Push remote changed"):
                    quotaforge.managed_checkout(data_dir, spec, mock.Mock())

        self.assertFalse(any(call.args[1] == "fetch" for call in git_mock.call_args_list))


class BackgroundProcessTests(unittest.TestCase):
    def test_expired_cycle_does_not_launch_codex(self):
        with mock.patch.object(quotaforge.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(quotaforge.CyclePaused, "deadline"):
                quotaforge.run_codex_improvement(
                    pathlib.Path("repo"), {}, "run-1", 0, time.monotonic() - 1
                )

        popen.assert_not_called()

    def test_returned_user_does_not_launch_codex(self):
        with mock.patch.object(quotaforge, "idle_minutes", return_value=0):
            with mock.patch.object(quotaforge.subprocess, "Popen") as popen:
                with self.assertRaisesRegex(quotaforge.CyclePaused, "activity"):
                    quotaforge.run_codex_improvement(
                        pathlib.Path("repo"), {}, "run-1", 20, time.monotonic() + 10
                    )

        popen.assert_not_called()

    def test_forced_codex_termination_waits_for_process_exit(self):
        proc = mock.Mock()
        proc.wait.side_effect = [subprocess.TimeoutExpired("codex", 5), 0]

        quotaforge.terminate_process(proc)

        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()
        self.assertEqual(proc.wait.call_count, 2)

    def test_codex_rejects_non_object_structured_result(self):
        process = mock.Mock()
        process.poll.return_value = 0
        process.returncode = 0

        def write_invalid_result(args, **_kwargs):
            output = pathlib.Path(args[args.index("--output-last-message") + 1])
            output.write_text("[]", encoding="utf-8")
            return process

        with mock.patch.object(quotaforge, "command_path", return_value="codex"):
            with mock.patch.object(
                quotaforge.subprocess, "Popen", side_effect=write_invalid_result
            ):
                with self.assertRaisesRegex(
                    quotaforge.QuotaForgeError, "must be a JSON object"
                ):
                    quotaforge.run_codex_improvement(
                        pathlib.Path("repo"), {}, "run-1", 0, time.monotonic() + 10
                    )

    def test_codex_rejects_incomplete_structured_result(self):
        process = mock.Mock()
        process.poll.return_value = 0
        process.returncode = 0

        def write_incomplete_result(args, **_kwargs):
            output = pathlib.Path(args[args.index("--output-last-message") + 1])
            output.write_text('{"title":"fix","summary":"done","tests":"passed"}', encoding="utf-8")
            return process

        with mock.patch.object(quotaforge, "command_path", return_value="codex"):
            with mock.patch.object(
                quotaforge.subprocess, "Popen", side_effect=write_incomplete_result
            ):
                with self.assertRaisesRegex(
                    quotaforge.QuotaForgeError, "missing required fields or types"
                ):
                    quotaforge.run_codex_improvement(
                        pathlib.Path("repo"), {}, "run-1", 0, time.monotonic() + 10
                    )

    def test_codex_invalid_utf8_result_reports_a_quota_forge_error(self):
        process = mock.Mock()
        process.poll.return_value = 0
        process.returncode = 0

        def write_invalid_result(args, **_kwargs):
            output = pathlib.Path(args[args.index("--output-last-message") + 1])
            output.write_bytes(b"\xff")
            return process

        with mock.patch.object(quotaforge, "command_path", return_value="codex"):
            with mock.patch.object(
                quotaforge.subprocess, "Popen", side_effect=write_invalid_result
            ):
                with self.assertRaisesRegex(
                    quotaforge.QuotaForgeError, "no valid structured result"
                ):
                    quotaforge.run_codex_improvement(
                        pathlib.Path("repo"), {}, "run-1", 0, time.monotonic() + 10
                    )

    def test_balloon_truncation_keeps_escaped_quotes_intact(self):
        title = "a" * 62 + "'"
        message = "b" * 254 + "'"
        with mock.patch.object(quotaforge.os, "name", "nt"):
            with mock.patch.object(quotaforge.subprocess, "Popen") as popen:
                quotaforge.notify({"notifications": {}}, title, message, mock.Mock())

        script = popen.call_args.args[0][-1]
        self.assertIn("$n.BalloonTipTitle='" + "a" * 62 + "''';", script)
        self.assertIn("$n.BalloonTipText='" + "b" * 254 + "''';", script)

    def test_codex_process_is_stopped_if_session_persistence_fails(self):
        session_id = "0199a213-81c0-7800-8aa1-bbab2a035a53"
        process = mock.Mock()
        process.poll.return_value = None

        with mock.patch.object(quotaforge, "codex_exec_args", return_value=["codex"]):
            with mock.patch.object(quotaforge.subprocess, "Popen", return_value=process):
                with mock.patch.object(
                    quotaforge, "session_id_from_events", return_value=session_id
                ):
                    with mock.patch.object(quotaforge, "terminate_process") as terminate:
                        with self.assertRaisesRegex(OSError, "persistence failed"):
                            quotaforge.run_codex_improvement(
                                pathlib.Path("repo"),
                                {},
                                "run-1",
                                0,
                                time.monotonic() + 10,
                                on_session_started=mock.Mock(
                                    side_effect=OSError("persistence failed")
                                ),
                            )

        terminate.assert_called_once_with(process)

    @unittest.skipUnless(sys.platform == "win32", "Windows balloon notification test")
    def test_balloon_launch_failure_does_not_fail_completed_cycle(self):
        logger = mock.Mock()
        with mock.patch.object(
            quotaforge.subprocess, "Popen", side_effect=OSError("launch failed")
        ):
            with mock.patch.dict(quotaforge.os.environ, {"QUOTAFORGE_WEBHOOK_URL": ""}):
                quotaforge.notify({"notifications": {}}, "Done", "Cycle complete", logger)

        logger.write.assert_called_once_with("notification_failed", error="launch failed")

    def test_app_server_request_times_out_when_server_stays_silent(self):
        real_popen = subprocess.Popen
        processes = []

        def silent_server(_args, **kwargs):
            proc = real_popen(
                [sys.executable, "-c", "import time; time.sleep(60)"], **kwargs
            )
            processes.append(proc)
            return proc

        with mock.patch.object(quotaforge, "command_path", return_value="codex"):
            with mock.patch.object(quotaforge.subprocess, "Popen", side_effect=silent_server):
                started = time.monotonic()
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Timed out"):
                    quotaforge.app_server_request("account/rateLimits/read", timeout=0.2)

        self.assertLess(time.monotonic() - started, 5)
        self.assertIsNotNone(processes[0].poll())

    def test_app_server_closed_input_reports_a_quota_forge_error(self):
        process = mock.Mock()
        process.stdin.write.side_effect = BrokenPipeError("closed pipe")
        process.stderr = io.StringIO()
        process.poll.return_value = 0

        with mock.patch.object(quotaforge, "command_path", return_value="codex"):
            with mock.patch.object(quotaforge.subprocess, "Popen", return_value=process):
                with self.assertRaisesRegex(
                    quotaforge.QuotaForgeError, "closed its input before responding"
                ):
                    quotaforge.app_server_request("account/rateLimits/read")

    def test_app_server_request_drains_stderr_before_response(self):
        real_popen = subprocess.Popen
        server = (
            "import json, sys\n"
            "for _ in range(3): sys.stdin.readline()\n"
            "sys.stderr.write('x' * 1048576)\n"
            "sys.stderr.flush()\n"
            "print(json.dumps({'id': 2, 'result': {'ok': True}}), flush=True)\n"
        )

        def noisy_server(_args, **kwargs):
            return real_popen([sys.executable, "-c", server], **kwargs)

        with mock.patch.object(quotaforge, "command_path", return_value="codex"):
            with mock.patch.object(quotaforge.subprocess, "Popen", side_effect=noisy_server):
                result = quotaforge.app_server_request("account/rateLimits/read", timeout=5)

        self.assertEqual(result, {"ok": True})

    def test_app_server_request_rejects_non_object_response(self):
        process = mock.Mock()
        process.stdin = io.StringIO()
        process.stdout = io.StringIO("[]\n")
        process.stderr = io.StringIO()
        process.poll.return_value = 0

        with mock.patch.object(quotaforge, "command_path", return_value="codex"):
            with mock.patch.object(quotaforge.subprocess, "Popen", return_value=process):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "non-object response"):
                    quotaforge.app_server_request("account/rateLimits/read")

    def test_app_server_request_reports_initialization_error(self):
        process = mock.Mock()
        process.stdin = io.StringIO()
        process.stdout = io.StringIO('{"id": 1, "error": {"message": "unsupported client"}}\n')
        process.stderr = io.StringIO()
        process.poll.return_value = 0

        with mock.patch.object(quotaforge, "command_path", return_value="codex"):
            with mock.patch.object(quotaforge.subprocess, "Popen", return_value=process):
                with self.assertRaisesRegex(
                    quotaforge.QuotaForgeError, "initialization failed.*unsupported client"
                ):
                    quotaforge.app_server_request("account/rateLimits/read", timeout=0.1)

    def test_app_server_exit_without_response_is_not_reported_as_timeout(self):
        process = mock.Mock()
        process.stdin = io.StringIO()
        process.stdout = io.StringIO("")
        process.stderr = io.StringIO("startup failed")
        process.poll.return_value = 1

        with mock.patch.object(quotaforge, "command_path", return_value="codex"):
            with mock.patch.object(quotaforge.subprocess, "Popen", return_value=process):
                with self.assertRaisesRegex(
                    quotaforge.QuotaForgeError, "exited without a response.*startup failed"
                ):
                    quotaforge.app_server_request("account/rateLimits/read")

    def test_child_processes_use_no_console_flag_on_windows(self):
        expected = (
            getattr(quotaforge.subprocess, "CREATE_NO_WINDOW", 0)
            if quotaforge.os.name == "nt"
            else 0
        )
        self.assertEqual(quotaforge.hidden_process_flags(), expected)

    def test_bundled_codex_selects_newest_desktop_runtime(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime_root = pathlib.Path(temporary) / "OpenAI" / "Codex" / "bin"
            older = runtime_root / "old" / "codex.exe"
            newer = runtime_root / "new" / "codex.exe"
            older.parent.mkdir(parents=True)
            newer.parent.mkdir(parents=True)
            older.touch()
            time.sleep(0.01)
            newer.touch()
            self.assertEqual(
                quotaforge.bundled_codex_path(pathlib.Path(temporary)), str(newer)
            )

    def test_bundled_codex_skips_runtime_removed_during_discovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime_root = pathlib.Path(temporary) / "OpenAI" / "Codex" / "bin"
            available = runtime_root / "available" / "codex.exe"
            removed = runtime_root / "removed" / "codex.exe"
            available.parent.mkdir(parents=True)
            removed.parent.mkdir(parents=True)
            available.touch()
            removed.touch()
            real_stat = pathlib.Path.stat

            def stat_unless_removed(path, *args, **kwargs):
                if path == removed:
                    raise FileNotFoundError(path)
                return real_stat(path, *args, **kwargs)

            with mock.patch.object(pathlib.Path, "stat", stat_unless_removed):
                self.assertEqual(
                    quotaforge.bundled_codex_path(pathlib.Path(temporary)),
                    str(available),
                )

    @unittest.skipUnless(sys.platform == "win32", "Windows Codex resolver test")
    def test_command_path_prefers_bundled_codex_over_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            bundled = (
                pathlib.Path(temporary)
                / "OpenAI"
                / "Codex"
                / "bin"
                / "current"
                / "codex.exe"
            )
            bundled.parent.mkdir(parents=True)
            bundled.touch()
            with mock.patch.dict(quotaforge.os.environ, {"LOCALAPPDATA": temporary}):
                with mock.patch.object(quotaforge.shutil, "which", return_value="old-codex.cmd"):
                    self.assertEqual(quotaforge.command_path("codex"), str(bundled))


class ContinuationTests(unittest.TestCase):
    def test_ready_continuation_rejects_non_string_commit(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        continuation = {"result": {"commit": ["saved-commit"]}}

        with mock.patch.object(quotaforge, "git") as git_mock:
            with self.assertRaisesRegex(
                quotaforge.QuotaForgeError, "Completed continuation state is invalid"
            ):
                quotaforge.publish_attempt(
                    pathlib.Path("repo"), pathlib.Path("data"), spec, {}, continuation
                )

        git_mock.assert_not_called()

    def test_invalid_utf8_continuation_reports_a_quota_forge_error(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = pathlib.Path(temporary)
            path = quotaforge.continuation_file(data_dir, spec)
            path.parent.mkdir(parents=True)
            path.write_bytes(b"\xff")

            with self.assertRaisesRegex(quotaforge.QuotaForgeError, "not valid UTF-8"):
                quotaforge.load_continuation(data_dir, spec)

    def test_unreadable_continuation_reports_a_quota_forge_error(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        with mock.patch.object(pathlib.Path, "read_text", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Cannot read continuation"):
                quotaforge.load_continuation(pathlib.Path("data"), spec)

    @staticmethod
    def git(repo, *args):
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def test_ready_continuation_refuses_to_publish_changed_head(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        continuation = {
            "targetBranch": "master",
            "workBranch": "quotaforge/wip/test",
            "result": {"commit": "saved-commit"},
        }

        def fake_git(_repo, *args, **_kwargs):
            if args == ("rev-parse", "HEAD"):
                return "different-commit"
            if args == ("rev-parse", "--verify", "saved-commit"):
                return "saved-commit"
            self.fail(f"Unexpected Git command: {args}")

        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock:
                with self.assertRaisesRegex(
                    quotaforge.QuotaForgeError, "history changed"
                ):
                    quotaforge.publish_attempt(
                        pathlib.Path(temporary),
                        pathlib.Path(temporary),
                        spec,
                        {"behavior": {"push": True}},
                        continuation,
                    )

        self.assertFalse(any(call.args[1] == "push" for call in git_mock.call_args_list))

    def test_ready_continuation_refuses_to_publish_dirty_checkout(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        continuation = {
            "targetBranch": "master",
            "workBranch": "quotaforge/wip/test",
            "result": {"commit": "saved-commit"},
        }

        def fake_git(_repo, *args, **_kwargs):
            if args in {("rev-parse", "HEAD"), ("rev-parse", "--verify", "saved-commit")}:
                return "saved-commit"
            if args == ("status", "--porcelain"):
                return " M README.md"
            self.fail(f"Unexpected Git command: {args}")

        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock:
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "checkout is dirty"):
                    quotaforge.publish_attempt(
                        pathlib.Path(temporary),
                        pathlib.Path(temporary),
                        spec,
                        {"behavior": {"push": True}},
                        continuation,
                    )

        self.assertFalse(any(call.args[1] == "push" for call in git_mock.call_args_list))

    def test_ready_continuation_refuses_to_publish_changed_push_remote(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        continuation = {
            "targetBranch": "master",
            "workBranch": "quotaforge/wip/test",
            "result": {"commit": "saved-commit"},
        }

        def fake_git(_repo, *args, **_kwargs):
            if args in {("rev-parse", "HEAD"), ("rev-parse", "--verify", "saved-commit")}:
                return "saved-commit"
            if args == ("status", "--porcelain"):
                return ""
            if args == ("remote", "get-url", "--push", "--all", "origin"):
                return "https://github.com/Other/repo.git"
            self.fail(f"Unexpected Git command: {args}")

        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock:
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Push remote changed"):
                    quotaforge.publish_attempt(
                        pathlib.Path(temporary),
                        pathlib.Path(temporary),
                        spec,
                        {"behavior": {"push": True}},
                        continuation,
                    )

        self.assertFalse(any(call.args[1] == "push" for call in git_mock.call_args_list))

    def test_ready_continuation_refuses_multiple_push_urls(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        continuation = {
            "targetBranch": "master",
            "workBranch": "quotaforge/wip/test",
            "result": {"commit": "saved-commit"},
        }

        def fake_git(_repo, *args, **_kwargs):
            if args in {("rev-parse", "HEAD"), ("rev-parse", "--verify", "saved-commit")}:
                return "saved-commit"
            if args == ("status", "--porcelain"):
                return ""
            if args == ("remote", "get-url", "--push", "--all", "origin"):
                return f"{spec.url}\nhttps://github.com/Other/repo.git"
            self.fail(f"Unexpected Git command: {args}")

        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock:
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "Push remote changed"):
                    quotaforge.publish_attempt(
                        pathlib.Path(temporary),
                        pathlib.Path(temporary),
                        spec,
                        {"behavior": {"push": True}},
                        continuation,
                    )

        self.assertFalse(any(call.args[1] == "push" for call in git_mock.call_args_list))

    def test_extracts_session_id_from_json_events(self):
        session_id = "0199a213-81c0-7800-8aa1-bbab2a035a53"
        with tempfile.TemporaryDirectory() as temporary:
            events = pathlib.Path(temporary) / "events.jsonl"
            events.write_text(
                'null\n[]\n{"type":"turn.started"}\n'
                f'{{"type":"thread.started","thread_id":"{session_id}"}}\n',
                encoding="utf-8",
            )
            self.assertEqual(quotaforge.session_id_from_events(events), session_id)

    def test_initial_exec_is_persistent_and_resume_targets_saved_session(self):
        repo = pathlib.Path("repo")
        schema = pathlib.Path("schema.json")
        output = pathlib.Path("output.json")
        session_id = "0199a213-81c0-7800-8aa1-bbab2a035a53"
        with mock.patch.object(quotaforge, "command_path", return_value="codex.exe"):
            initial = quotaforge.codex_exec_args(repo, {}, "run-1", schema, output, None)
            resumed = quotaforge.codex_exec_args(
                repo, {}, "run-1", schema, output, session_id
            )
        self.assertNotIn("--ephemeral", initial)
        self.assertEqual(initial[:2], ["codex.exe", "exec"])
        self.assertEqual(resumed[:3], ["codex.exe", "exec", "resume"])
        self.assertIn(session_id, resumed)

    def test_paused_run_preserves_work_branch_and_session(self):
        repo = pathlib.Path("managed-repo")
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        logger = mock.Mock()
        session_id = "0199a213-81c0-7800-8aa1-bbab2a035a53"
        revisions = iter(["base-sha", "preflight-sha"])

        def fake_git(_repo, *args, **_kwargs):
            if args == ("branch", "--show-current"):
                return "master"
            if args == ("rev-parse", "HEAD"):
                return next(revisions)
            return ""

        with tempfile.TemporaryDirectory() as temporary:
            data_dir = pathlib.Path(temporary)
            with mock.patch.object(quotaforge, "managed_checkout", return_value=repo):
                with mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock:
                    with mock.patch.object(
                        quotaforge,
                        "run_codex_improvement",
                        side_effect=quotaforge.CyclePaused("Cycle deadline reached.", session_id),
                    ):
                        with self.assertRaises(quotaforge.CyclePaused):
                            quotaforge.improve_once(
                                data_dir,
                                spec,
                                {},
                                logger,
                                0,
                                time.monotonic() + 10,
                                False,
                            )
            continuation = quotaforge.load_continuation(data_dir, spec)

        self.assertIsNotNone(continuation)
        self.assertEqual(continuation["sessionId"], session_id)
        self.assertTrue(continuation["workBranch"].startswith("quotaforge/wip/"))
        self.assertNotIn(mock.call(repo, "reset", "--hard", "base-sha"), git_mock.mock_calls)

    def test_next_attempt_resumes_saved_run_and_session(self):
        repo = pathlib.Path("managed-repo")
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        session_id = "0199a213-81c0-7800-8aa1-bbab2a035a53"
        continuation = {
            "version": 1,
            "phase": "working",
            "repo": spec.slug,
            "runId": "run-1",
            "targetBranch": "master",
            "workBranch": "quotaforge/wip/Owner-repo-run-1",
            "baseCommit": "base-sha",
            "preflightCommit": "preflight-sha",
            "sessionId": session_id,
            "startedAt": "2026-09-10T07:00:00+00:00",
        }
        logger = mock.Mock()
        deadline = time.monotonic() + 10

        with tempfile.TemporaryDirectory() as temporary:
            data_dir = pathlib.Path(temporary)
            quotaforge.save_continuation(data_dir, spec, continuation)
            with mock.patch.object(
                quotaforge, "managed_checkout", return_value=repo
            ) as checkout_mock:
                with mock.patch.object(quotaforge, "git") as git_mock:
                    with mock.patch.object(
                        quotaforge,
                        "run_codex_improvement",
                        side_effect=quotaforge.CyclePaused(
                            "Cycle deadline reached.", session_id
                        ),
                    ) as run_mock:
                        with self.assertRaises(quotaforge.CyclePaused):
                            quotaforge.improve_once(
                                data_dir, spec, {}, logger, 20, deadline, False
                            )

            saved = quotaforge.load_continuation(data_dir, spec)

        checkout_mock.assert_called_once()
        self.assertEqual(checkout_mock.call_args.args[:3], (data_dir, spec, logger))
        self.assertEqual(checkout_mock.call_args.args[3]["runId"], "run-1")
        self.assertEqual(checkout_mock.call_args.args[3]["sessionId"], session_id)
        run_mock.assert_called_once()
        self.assertEqual(
            run_mock.call_args.args[:6],
            (repo, {}, "run-1", 20, deadline, session_id),
        )
        self.assertTrue(callable(run_mock.call_args.args[6]))
        git_mock.assert_not_called()
        self.assertEqual(saved["runId"], "run-1")
        self.assertEqual(saved["sessionId"], session_id)

    def test_real_git_work_survives_pause_then_publishes_on_resume(self):
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        session_id = "0199a213-81c0-7800-8aa1-bbab2a035a53"
        logger = mock.Mock()

        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            data_dir = root / "data"
            repo = data_dir / "repos" / "Owner" / "repo"
            remote = root / "remote.git"
            repo.mkdir(parents=True)
            self.git(root, "init", "--bare", "--initial-branch=master", str(remote))
            self.git(repo, "init", "--initial-branch=master")
            self.git(repo, "config", "user.name", "QuotaForge Tests")
            self.git(repo, "config", "user.email", "quotaforge-tests@example.invalid")
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            self.git(repo, "add", "README.md")
            self.git(repo, "commit", "-m", "base")
            self.git(repo, "remote", "add", "origin", str(remote))
            self.git(repo, "push", "-u", "origin", "master")

            def pause_with_work(*args):
                (repo / "improvement.txt").write_text("preserved\n", encoding="utf-8")
                args[6](session_id)
                raise quotaforge.CyclePaused("Cycle deadline reached.", session_id)

            with mock.patch.object(quotaforge, "normalize_github_url", return_value=spec):
                with mock.patch.object(
                    quotaforge, "run_codex_improvement", side_effect=pause_with_work
                ):
                    with self.assertRaises(quotaforge.CyclePaused):
                        quotaforge.improve_once(
                            data_dir,
                            spec,
                            {"behavior": {"push": True}},
                            logger,
                            0,
                            time.monotonic() + 10,
                            False,
                        )

            continuation = quotaforge.load_continuation(data_dir, spec)
            self.assertIsNotNone(continuation)
            self.assertEqual(self.git(repo, "branch", "--show-current"), continuation["workBranch"])
            self.assertEqual((repo / "improvement.txt").read_text(encoding="utf-8"), "preserved\n")

            result = {
                "title": "preserve paused work",
                "summary": "Verified resumable work.",
                "tests": "temporary Git lifecycle",
                "noChange": False,
            }
            with mock.patch.object(quotaforge, "normalize_github_url", return_value=spec):
                with mock.patch.object(
                    quotaforge,
                    "run_codex_improvement",
                    return_value=(result, session_id),
                ):
                    published = quotaforge.improve_once(
                        data_dir,
                        spec,
                        {"behavior": {"push": True}},
                        logger,
                        0,
                        time.monotonic() + 10,
                        False,
                    )

            self.assertEqual(self.git(repo, "branch", "--show-current"), "master")
            self.assertEqual(self.git(repo, "rev-list", "--count", "HEAD"), "3")
            self.assertEqual(
                self.git(repo, "rev-parse", "HEAD"),
                self.git(remote, "rev-parse", "refs/heads/master"),
            )
            self.assertEqual((repo / "improvement.txt").read_text(encoding="utf-8"), "preserved\n")
            self.assertIsNone(quotaforge.load_continuation(data_dir, spec))
            self.assertEqual(published["title"], "preserve paused work")


class FailedAttemptTests(unittest.TestCase):
    def test_changes_disappearing_during_staging_report_no_change(self):
        repo = pathlib.Path("managed-repo")
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        revisions = iter(["base-sha", "preflight-sha"])

        def fake_git(_repo, *args, **_kwargs):
            if args == ("branch", "--show-current"):
                return "master"
            if args == ("rev-parse", "HEAD"):
                return next(revisions)
            return ""

        with tempfile.TemporaryDirectory() as temporary:
            data_dir = pathlib.Path(temporary)
            with (
                mock.patch.object(quotaforge, "managed_checkout", return_value=repo),
                mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock,
                mock.patch.object(
                    quotaforge, "changed_paths", side_effect=[["src/fix.py"], []]
                ),
                mock.patch.object(
                    quotaforge, "run_codex_improvement",
                    return_value=({"title": "small fix", "noChange": False}, None),
                ),
            ):
                result = quotaforge.improve_once(
                    data_dir, spec, {}, mock.Mock(), 0,
                    time.monotonic() + 10, False,
                )
            self.assertIsNone(quotaforge.load_continuation(data_dir, spec))

        self.assertTrue(result["noChange"])
        git_mock.assert_any_call(repo, "reset", "--hard", "base-sha")
        self.assertFalse(
            any(call.args[1:3] == ("commit", "-m") for call in git_mock.call_args_list)
        )

    def test_sensitive_file_staged_after_initial_scan_is_not_committed(self):
        repo = pathlib.Path("managed-repo")
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        revisions = iter(["base-sha", "preflight-sha"])

        def fake_git(_repo, *args, **_kwargs):
            if args == ("branch", "--show-current"):
                return "master"
            if args == ("rev-parse", "HEAD"):
                return next(revisions)
            return ""

        with tempfile.TemporaryDirectory() as temporary:
            with (
                mock.patch.object(quotaforge, "managed_checkout", return_value=repo),
                mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock,
                mock.patch.object(
                    quotaforge, "changed_paths",
                    side_effect=[["src/fix.py"], ["src/fix.py", ".env"]],
                ),
                mock.patch.object(
                    quotaforge, "run_codex_improvement",
                    return_value=({"title": "small fix", "noChange": False}, None),
                ),
            ):
                with self.assertRaisesRegex(quotaforge.QuotaForgeError, "sensitive paths"):
                    quotaforge.improve_once(
                        pathlib.Path(temporary), spec, {}, mock.Mock(), 0,
                        time.monotonic() + 10, False,
                    )

        git_mock.assert_any_call(repo, "add", "--all")
        git_mock.assert_any_call(repo, "reset", "--hard", "base-sha")
        self.assertFalse(
            any(call.args[1:3] == ("commit", "-m") for call in git_mock.call_args_list)
        )

    def test_codex_result_cannot_replace_managed_commit_metadata(self):
        repo = pathlib.Path("managed-repo")
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        revisions = iter(["base-sha", "preflight-sha", "actual-commit"])

        def fake_git(_repo, *args, **_kwargs):
            if args == ("branch", "--show-current"):
                return "main"
            if args in {("rev-parse", "HEAD"), ("rev-parse", "--short", "HEAD")}:
                return next(revisions)
            return ""

        claimed = {
            "title": "small fix",
            "summary": "done",
            "tests": "passed",
            "noChange": False,
            "repo": "Other/repo",
            "runId": "other-run",
            "commit": "other-commit",
            "paths": ["other-path"],
        }
        with tempfile.TemporaryDirectory() as temporary:
            with (
                mock.patch.object(quotaforge, "managed_checkout", return_value=repo),
                mock.patch.object(quotaforge, "git", side_effect=fake_git),
                mock.patch.object(quotaforge, "changed_paths", return_value=["src/file.py"]),
                mock.patch.object(quotaforge, "run_codex_improvement", return_value=(claimed, None)),
                mock.patch.object(quotaforge, "publish_attempt", side_effect=lambda *args: args[4]["result"]),
            ):
                result = quotaforge.improve_once(
                    pathlib.Path(temporary), spec, {}, mock.Mock(), 0,
                    time.monotonic() + 10, False,
                )

        self.assertEqual(result["repo"], spec.slug)
        self.assertNotEqual(result["runId"], "other-run")
        self.assertEqual(result["commit"], "actual-commit")
        self.assertEqual(result["paths"], ["src/file.py"])

    def test_empty_checkout_reports_no_change_even_if_codex_claims_change(self):
        repo = pathlib.Path("managed-repo")
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        revisions = iter(["base-sha", "preflight-sha"])

        def fake_git(_repo, *args, **_kwargs):
            if args == ("branch", "--show-current"):
                return "master"
            if args == ("rev-parse", "HEAD"):
                return next(revisions)
            return ""

        with tempfile.TemporaryDirectory() as temporary:
            data_dir = pathlib.Path(temporary)
            with mock.patch.object(quotaforge, "managed_checkout", return_value=repo):
                with mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock:
                    with mock.patch.object(quotaforge, "changed_paths", return_value=[]):
                        with mock.patch.object(
                            quotaforge, "run_codex_improvement",
                            return_value=({
                                "noChange": False, "summary": "No files changed",
                                "repo": "Other/repo", "runId": "other-run",
                            }, None),
                        ):
                            result = quotaforge.improve_once(
                                data_dir, spec, {}, mock.Mock(), 0,
                                time.monotonic() + 10, False,
                            )

            self.assertIsNone(quotaforge.load_continuation(data_dir, spec))

        self.assertTrue(result["noChange"])
        self.assertEqual(result["repo"], spec.slug)
        self.assertNotEqual(result["runId"], "other-run")
        git_mock.assert_any_call(repo, "reset", "--hard", "base-sha")
        self.assertFalse(any(call.args[1] == "add" for call in git_mock.call_args_list))

    def test_failed_codex_run_removes_local_preflight_and_changes(self):
        repo = pathlib.Path("managed-repo")
        spec = quotaforge.RepoSpec(
            "https://github.com/Owner/repo.git", "Owner", "repo", None
        )
        logger = mock.Mock()

        revisions = iter(["base-sha", "preflight-sha"])

        def fake_git(_repo, *args, **_kwargs):
            if args == ("branch", "--show-current"):
                return "master"
            if args == ("rev-parse", "HEAD"):
                return next(revisions)
            return ""

        with tempfile.TemporaryDirectory() as temporary:
            data_dir = pathlib.Path(temporary)
            with mock.patch.object(quotaforge, "managed_checkout", return_value=repo):
                with mock.patch.object(quotaforge, "git", side_effect=fake_git) as git_mock:
                    with mock.patch.object(
                        quotaforge,
                        "run_codex_improvement",
                        side_effect=quotaforge.QuotaForgeError("incompatible runtime"),
                    ):
                        with self.assertRaises(quotaforge.QuotaForgeError):
                            quotaforge.improve_once(
                                data_dir,
                                spec,
                                {},
                                logger,
                                0,
                                time.monotonic() + 10,
                                False,
                            )
            self.assertIsNone(quotaforge.load_continuation(data_dir, spec))

        git_mock.assert_any_call(repo, "reset", "--hard", "base-sha")
        git_mock.assert_any_call(repo, "clean", "-fd")


@unittest.skipUnless(sys.platform == "win32", "Windows file locking test")
class LockTests(unittest.TestCase):
    def test_second_cycle_lock_is_reported_as_expected_contention(self):
        with tempfile.TemporaryDirectory() as temporary:
            lock_path = pathlib.Path(temporary) / "quotaforge.lock"
            first = quotaforge.acquire_lock(lock_path)
            try:
                with self.assertRaises(quotaforge.CycleAlreadyRunning):
                    quotaforge.acquire_lock(lock_path)
            finally:
                first.close()


if __name__ == "__main__":
    unittest.main()
