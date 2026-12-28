"""
Unit tests for the main entry point functionality in fanficdownload.py.

These tests focus on the main() function that orchestrates application startup,
configuration loading, process management initialization, and shutdown handling.
"""

import argparse
import importlib
import sys
import unittest
from unittest.mock import MagicMock, patch
from typing import NamedTuple
from parameterized import parameterized


import fanficdownload
import ff_logging
from services import bootstrap  # noqa: E402
from config import (
    AppConfig,
    ConfigError,
    ConfigValidationError,
)  # noqa: E402


class TestFanficDownloadMain(unittest.TestCase):
    """Test the main() function and argument parsing in fanficdownload.py."""

    def setUp(self):
        """Set up common test fixtures."""
        # Create mock config with nested attribute structure
        self.mock_config = MagicMock(spec=AppConfig)

        # Set up email config
        self.mock_config.email = MagicMock()
        self.mock_config.email.email = "test@example.com"
        self.mock_config.email.server = "imap.gmail.com"
        self.mock_config.email.mailbox = "INBOX"
        self.mock_config.email.sleep_time = 60
        self.mock_config.email.disabled_sites = ["fanfiction"]

        # Set up calibre config
        self.mock_config.calibre = MagicMock()
        self.mock_config.calibre.path = "/test/calibre"
        self.mock_config.calibre.default_ini = None
        self.mock_config.calibre.personal_ini = None
        self.mock_config.calibre.update_method = "update"

        # Set up pushbullet config
        self.mock_config.pushbullet = MagicMock()
        self.mock_config.pushbullet.enabled = False

        # Set up apprise config
        self.mock_config.apprise = MagicMock()
        self.mock_config.apprise.urls = []

        # Set up process config
        self.mock_config.process = MagicMock()
        self.mock_config.process.enable_monitoring = True
        self.mock_config.process.auto_restart = True

        # Set up retry config
        self.mock_config.retry = MagicMock()

        # Set up web config
        self.mock_config.web = MagicMock()
        self.mock_config.web.enabled = False
        self.mock_config.web.history_db_path = "/data/history.db"

        # Set up library_poller config
        self.mock_config.library_poller = MagicMock()
        self.mock_config.library_poller.enabled = False

        # Set up top-level config
        self.mock_config.max_workers = 4

    def tearDown(self):
        """Clean up logging and process state after each test."""
        ff_logging.set_web_enabled(True)
        ff_logging.set_log_forward_queue(None)

    class ParseArgumentsTestCase(NamedTuple):
        name: str
        sys_argv: list[str]
        expected_config: str
        expected_verbose: bool

    @parameterized.expand(
        [
            ("defaults", ["fanficdownload.py"], "../config.default/config.toml", False),
            (
                "custom_config",
                ["fanficdownload.py", "--config", "/custom/config.toml"],
                "/custom/config.toml",
                False,
            ),
            (
                "verbose_flag",
                ["fanficdownload.py", "--verbose"],
                "../config.default/config.toml",
                True,
            ),
            (
                "both_flags",
                ["fanficdownload.py", "--config", "/test/config.toml", "--verbose"],
                "/test/config.toml",
                True,
            ),
        ]
    )
    def test_parse_arguments(self, name, sys_argv, expected_config, expected_verbose):
        """Test parse_arguments with various argument combinations."""
        with patch("sys.argv", sys_argv):
            args = fanficdownload.parse_arguments()

        self.assertEqual(args.config, expected_config)
        self.assertEqual(args.verbose, expected_verbose)

    @patch("services.bootstrap.ConfigStore")
    @patch("services.bootstrap.HistoryWriter")
    @patch("services.bootstrap.HistoryRecorder")
    @patch("fanficdownload.ProcessManager")
    @patch("services.bootstrap.notification_wrapper.NotificationWrapper")
    @patch("services.bootstrap.EmailInfo")
    @patch("config.ConfigManager.load_config")
    @patch("fanficdownload.ff_logging.set_verbose")
    @patch("fanficdownload.ff_logging.log")
    @patch("fanficdownload.parse_arguments")
    @patch(
        "services.bootstrap.calibredb_utils.CalibreDBClient.get_calibre_version",
        return_value="5.0.0",
    )
    @patch("services.bootstrap.calibre_factory.create_calibre_client")
    def test_main_successful_startup(
        self,
        mock_calibre_client,
        mock_get_calibre_version,
        mock_parse_args,
        mock_log,
        mock_set_verbose,
        mock_load_config,
        mock_email_info,
        mock_notification,
        mock_process_manager,
        mock_history_recorder,
        mock_history_writer,
        mock_config_store,
    ):
        """Test successful main() execution path."""
        # Set up argument parsing
        mock_args = MagicMock()
        mock_args.config = "test_config.toml"
        mock_args.verbose = True
        mock_parse_args.return_value = mock_args

        # Set up configuration loading
        mock_load_config.return_value = self.mock_config

        # Set up process manager context
        mock_pm_instance = MagicMock()
        mock_process_manager.return_value.__enter__.return_value = mock_pm_instance
        mock_process_manager.return_value.__exit__.return_value = None

        # Mock multiprocessing Manager
        with patch("fanficdownload.mp.Manager") as mock_mp_manager:
            mock_manager_instance = MagicMock()
            mock_mp_manager.return_value.__enter__.return_value = mock_manager_instance
            mock_mp_manager.return_value.__exit__.return_value = None

            # Mock queue creation
            mock_queue = MagicMock()
            mock_manager_instance.Queue.return_value = mock_queue

            # Mock CalibreInfo
            with patch(
                "services.bootstrap.calibre_info.CalibreInfo"
            ) as mock_calibre_info:
                mock_cdb = MagicMock()
                mock_calibre_info.return_value = mock_cdb

                # Mock url_patterns.generate_url_parsers_from_fanficfare
                with patch(
                    "fanficdownload.url_patterns.generate_url_parsers_from_fanficfare",
                    return_value={"fanfiction": None, "other": None},
                ):
                    # Run main function
                    fanficdownload.main()

                    # Verify argument parsing
                    mock_parse_args.assert_called_once()

                    # Verify logging setup
                    mock_set_verbose.assert_called_once_with(True)

                    # Verify configuration loading
                    mock_load_config.assert_called_once_with("test_config.toml")

                    # Verify process manager initialization
                    mock_process_manager.assert_called_once_with(
                        config=self.mock_config
                    )

                    # Verify CalibreInfo setup receives CalibreConfig directly
                    mock_calibre_info.assert_called_once_with(
                        self.mock_config.calibre,
                        mock_manager_instance,
                    )

                    mock_calibre_client.assert_called_once_with(
                        mock_cdb,
                        mock_config_store.return_value,
                    )
                    mock_notification.assert_called_once_with(
                        self.mock_config,
                        mock_config_store.return_value,
                        mock_history_recorder.return_value,
                    )

                    # Verify process registration calls
                    # 1 supervisor
                    # 1 worker (max_workers=4 - 6 overhead = min 1)
                    self.assertEqual(mock_pm_instance.register_process.call_count, 2)

                    # Verify process manager lifecycle
                    mock_pm_instance.start_all.assert_called_once()
                    mock_pm_instance.wait_for_all.assert_called_once()

    @patch("services.bootstrap.EmailInfo")
    @patch("services.bootstrap.notification_wrapper.NotificationWrapper")
    @patch("config.ConfigManager.load_config")
    @patch("fanficdownload.ff_logging.set_verbose")
    @patch("fanficdownload.ff_logging.log_failure")
    @patch("fanficdownload.parse_arguments")
    @patch("sys.exit")
    @patch(
        "services.bootstrap.calibredb_utils.CalibreDBClient.get_calibre_version",
        return_value="5.0.0",
    )
    def test_main_config_error(
        self,
        mock_get_calibre_version,
        mock_sys_exit,
        mock_parse_args,
        mock_log_failure,
        mock_set_verbose,
        mock_load_config,
        mock_notification,
        mock_email_info,
    ):
        """Test main() handles ConfigError correctly."""
        # Set up argument parsing
        mock_args = MagicMock()
        mock_args.config = "invalid_config.toml"
        mock_args.verbose = False
        mock_parse_args.return_value = mock_args

        # Set up configuration loading to raise ConfigError on first call
        mock_load_config.side_effect = ConfigError("Invalid configuration file")

        # Make sys.exit raise SystemExit so function actually exits
        mock_sys_exit.side_effect = SystemExit(1)

        # Run main function and expect SystemExit
        with self.assertRaises(SystemExit):
            fanficdownload.main()

        # Verify error handling
        mock_log_failure.assert_called_once_with(
            "Configuration error: Invalid configuration file"
        )
        mock_sys_exit.assert_called_once_with(1)

    @patch("services.bootstrap.EmailInfo")
    @patch("services.bootstrap.notification_wrapper.NotificationWrapper")
    @patch("config.ConfigManager.load_config")
    @patch("fanficdownload.ff_logging.set_verbose")
    @patch("fanficdownload.ff_logging.log_failure")
    @patch("fanficdownload.parse_arguments")
    @patch("sys.exit")
    @patch(
        "services.bootstrap.calibredb_utils.CalibreDBClient.get_calibre_version",
        return_value="5.0.0",
    )
    def test_main_config_validation_error(
        self,
        mock_get_calibre_version,
        mock_sys_exit,
        mock_parse_args,
        mock_log_failure,
        mock_set_verbose,
        mock_load_config,
        mock_notification,
        mock_email_info,
    ):
        """Test main() handles ConfigValidationError correctly."""
        # Set up argument parsing
        mock_args = MagicMock()
        mock_args.config = "invalid_config.toml"
        mock_args.verbose = False
        mock_parse_args.return_value = mock_args

        # Set up configuration loading to raise ConfigValidationError on first call
        mock_load_config.side_effect = ConfigValidationError("Validation failed")

        # Make sys.exit raise SystemExit so function actually exits
        mock_sys_exit.side_effect = SystemExit(1)

        # Run main function and expect SystemExit
        with self.assertRaises(SystemExit):
            fanficdownload.main()

        # Verify error handling
        mock_log_failure.assert_called_once_with(
            "Configuration validation failed: Validation failed"
        )
        mock_sys_exit.assert_called_once_with(1)

    @patch("services.bootstrap.EmailInfo")
    @patch("services.bootstrap.notification_wrapper.NotificationWrapper")
    @patch("config.ConfigManager.load_config")
    @patch("fanficdownload.ff_logging.set_verbose")
    @patch("fanficdownload.ff_logging.log_failure")
    @patch("fanficdownload.parse_arguments")
    @patch("sys.exit")
    @patch(
        "services.bootstrap.calibredb_utils.CalibreDBClient.get_calibre_version",
        return_value="5.0.0",
    )
    def test_main_unexpected_error(
        self,
        mock_get_calibre_version,
        mock_sys_exit,
        mock_parse_args,
        mock_log_failure,
        mock_set_verbose,
        mock_load_config,
        mock_notification,
        mock_email_info,
    ):
        """Test main() handles unexpected errors during configuration loading."""
        # Set up argument parsing
        mock_args = MagicMock()
        mock_args.config = "config.toml"
        mock_args.verbose = False
        mock_parse_args.return_value = mock_args

        # Set up configuration loading to raise unexpected error on first call
        mock_load_config.side_effect = Exception("Unexpected error")

        # Make sys.exit raise SystemExit so function actually exits
        mock_sys_exit.side_effect = SystemExit(1)

        # Run main function and expect SystemExit
        with self.assertRaises(SystemExit):
            fanficdownload.main()

        # Verify error handling
        mock_log_failure.assert_called_once_with(
            "Unexpected error loading configuration: Unexpected error"
        )
        mock_sys_exit.assert_called_once_with(1)

    @patch("services.bootstrap.ConfigStore")
    @patch("services.bootstrap.HistoryWriter")
    @patch("services.bootstrap.HistoryRecorder")
    @patch("fanficdownload.ProcessManager")
    @patch("services.bootstrap.notification_wrapper.NotificationWrapper")
    @patch("services.bootstrap.EmailInfo")
    @patch("config.ConfigManager.load_config")
    @patch("fanficdownload.ff_logging.set_verbose")
    @patch("fanficdownload.ff_logging.log")
    @patch("fanficdownload.parse_arguments")
    @patch(
        "services.bootstrap.calibredb_utils.CalibreDBClient.get_calibre_version",
        return_value="5.0.0",
    )
    @patch("services.bootstrap.calibre_factory.create_calibre_client")
    def test_main_keyboard_interrupt_handling(
        self,
        mock_calibre_client,
        mock_get_calibre_version,
        mock_parse_args,
        mock_log,
        mock_set_verbose,
        mock_load_config,
        mock_email_info,
        mock_notification,
        mock_process_manager,
        mock_history_recorder,
        mock_history_writer,
        mock_config_store,
    ):
        """Test main() handles KeyboardInterrupt correctly."""
        # Set up argument parsing
        mock_args = MagicMock()
        mock_args.config = "test_config.toml"
        mock_args.verbose = False
        mock_parse_args.return_value = mock_args

        # Set up configuration loading
        mock_load_config.return_value = self.mock_config

        # Set up process manager to raise KeyboardInterrupt
        mock_pm_instance = MagicMock()
        mock_pm_instance.wait_for_all.side_effect = KeyboardInterrupt("Test interrupt")
        mock_pm_instance._shutdown_event.is_set.return_value = False
        mock_pm_instance.wait_for_all.side_effect = [
            KeyboardInterrupt("Test interrupt"),
            True,
        ]

        mock_process_manager.return_value.__enter__.return_value = mock_pm_instance
        mock_process_manager.return_value.__exit__.return_value = None

        # Mock multiprocessing Manager
        with patch("fanficdownload.mp.Manager") as mock_mp_manager:
            mock_manager_instance = MagicMock()
            mock_mp_manager.return_value.__enter__.return_value = mock_manager_instance
            mock_mp_manager.return_value.__exit__.return_value = None

            # Mock queue creation
            mock_queue = MagicMock()
            mock_manager_instance.Queue.return_value = mock_queue

            # Mock CalibreInfo
            with patch(
                "services.bootstrap.calibre_info.CalibreInfo"
            ) as mock_calibre_info:
                mock_cdb = MagicMock()
                mock_calibre_info.return_value = mock_cdb

                # Mock url_patterns.generate_url_parsers_from_fanficfare
                with patch(
                    "fanficdownload.url_patterns.generate_url_parsers_from_fanficfare",
                    return_value={"fanfiction": None},
                ):
                    # Run main function
                    fanficdownload.main()

                    # Verify KeyboardInterrupt handling
                    mock_pm_instance.stop_all.assert_called_once()

    def test_log_configuration_details_with_and_without_default_ini(self):
        """Test log_configuration_details works cleanly with and without default_ini."""
        args = argparse.Namespace(config="test_config.toml")
        mock_config = MagicMock()
        mock_config.email.email = "user@test.com"
        mock_config.email.server = "imap.test.com"
        mock_config.email.mailbox = "INBOX"
        mock_config.email.sleep_time = 30
        mock_config.email.disabled_sites = []
        mock_config.calibre.path = "/test/library"
        mock_config.calibre.default_ini = None
        mock_config.calibre.personal_ini = "/test/personal.ini"
        mock_config.calibre.update_method = "update"
        mock_config.calibre.metadata_preservation_mode = "remove_add"
        mock_config.pushbullet.enabled = False
        mock_config.apprise.urls = []

        with patch("fanficdownload.ff_logging.log") as mock_log:
            bootstrap.log_configuration_details(mock_config, args, version="6.16.2")
            logged_messages = [call.args[0] for call in mock_log.call_args_list]
            self.assertTrue(
                any("Calibre Default INI: Packaged" in msg for msg in logged_messages)
            )

        mock_config.calibre.default_ini = "/custom/defaults.ini"
        with patch("fanficdownload.ff_logging.log") as mock_log:
            bootstrap.log_configuration_details(mock_config, args, version="6.16.2")
            logged_messages = [call.args[0] for call in mock_log.call_args_list]
            self.assertTrue(
                any(
                    "Calibre Default INI: /custom/defaults.ini" in msg
                    for msg in logged_messages
                )
            )

    def test_log_configuration_details_reports_email_ingest_status(self):
        """Test log_configuration_details reports Email Ingest Enabled/Disabled."""
        args = argparse.Namespace(config="test_config.toml")
        mock_config = MagicMock()
        mock_config.email.email = "user@test.com"
        mock_config.email.server = "imap.test.com"
        mock_config.email.mailbox = "INBOX"
        mock_config.email.sleep_time = 30
        mock_config.email.disabled_sites = []
        mock_config.calibre.path = "/test/library"
        mock_config.calibre.default_ini = None
        mock_config.calibre.personal_ini = "/test/personal.ini"
        mock_config.calibre.update_method = "update"
        mock_config.calibre.metadata_preservation_mode = "remove_add"
        mock_config.pushbullet.enabled = False
        mock_config.apprise.urls = []

        mock_config.email.enabled = True
        with patch("fanficdownload.ff_logging.log") as mock_log:
            bootstrap.log_configuration_details(mock_config, args, version="6.16.2")
            logged_messages = [call.args[0] for call in mock_log.call_args_list]
            self.assertTrue(
                any("Email Ingest: Enabled" in msg for msg in logged_messages)
            )

        mock_config.email.enabled = False
        with patch("fanficdownload.ff_logging.log") as mock_log:
            bootstrap.log_configuration_details(mock_config, args, version="6.16.2")
            logged_messages = [call.args[0] for call in mock_log.call_args_list]
            self.assertTrue(
                any("Email Ingest: Disabled" in msg for msg in logged_messages)
            )

    @patch("services.bootstrap.ConfigStore")
    @patch("services.bootstrap.HistoryWriter")
    @patch("services.bootstrap.HistoryRecorder")
    @patch("fanficdownload.ProcessManager")
    @patch("services.bootstrap.notification_wrapper.NotificationWrapper")
    @patch("services.bootstrap.EmailInfo")
    @patch("config.ConfigManager.load_config")
    @patch("services.bootstrap.ff_logging.set_web_enabled")
    @patch("fanficdownload.ff_logging.set_verbose")
    @patch("fanficdownload.ff_logging.log")
    @patch("fanficdownload.parse_arguments")
    @patch(
        "services.bootstrap.calibredb_utils.CalibreDBClient.get_calibre_version",
        return_value="5.0.0",
    )
    @patch("services.bootstrap.calibre_factory.create_calibre_client")
    def test_main_uses_native_mp_queues_and_gates_log_queue_on_web_enabled(
        self,
        mock_calibre_client,
        mock_get_calibre_version,
        mock_parse_args,
        mock_log,
        mock_set_verbose,
        mock_set_web_enabled,
        mock_load_config,
        mock_email_info,
        mock_notification,
        mock_process_manager,
        mock_history_recorder,
        mock_history_writer,
        mock_config_store,
    ):
        """main() uses native mp.Queue for fixed queues and only allocates log_queue when web.enabled is True."""
        mock_args = MagicMock(config="test_config.toml", verbose=False)
        mock_parse_args.return_value = mock_args
        mock_load_config.return_value = self.mock_config

        mock_pm_instance = MagicMock()
        mock_process_manager.return_value.__enter__.return_value = mock_pm_instance
        mock_process_manager.return_value.__exit__.return_value = None

        with (
            patch("fanficdownload.mp.Manager") as mock_mp_manager,
            patch("services.bootstrap.mp.Queue") as mock_native_queue,
            patch("services.bootstrap.calibre_info.CalibreInfo"),
            patch(
                "fanficdownload.url_patterns.generate_url_parsers_from_fanficfare",
                return_value={"fanfiction": None},
            ),
        ):
            mock_manager_instance = MagicMock()
            mock_mp_manager.return_value.__enter__.return_value = mock_manager_instance
            mock_mp_manager.return_value.__exit__.return_value = None

            # Case 1: web.enabled = False -> 4 native mp.Queue calls (ingress, waiting, scale_queue, history), no log_queue
            self.mock_config.web.enabled = False
            fanficdownload.main()
            self.assertEqual(mock_native_queue.call_count, 4)
            mock_set_web_enabled.assert_called_with(False)

            # Case 2: web.enabled = True -> 5 native mp.Queue calls (ingress, waiting, scale_queue, log_queue, history)
            mock_native_queue.reset_mock()
            mock_set_web_enabled.reset_mock()
            self.mock_config.web.enabled = True
            self.mock_config.web.port = 8080
            self.mock_config.web.host = "0.0.0.0"
            with patch("services.bootstrap.mp.Event") as mock_native_event:
                fanficdownload.main()
                self.assertEqual(mock_native_queue.call_count, 5)
                # 5 native mp.Event calls: web_restart_event, supervisor_restart_event, worker_restart_event, check_emails_event, sync_poller_event
                self.assertEqual(mock_native_event.call_count, 5)
                mock_set_web_enabled.assert_called_with(True)

    def test_python_version_guard_raises_on_unsupported_python(self):
        """Test that attempting to load with Python < 3.15 raises RuntimeError."""
        with patch.object(sys, "version_info", (3, 14, 0)):
            with self.assertRaises(RuntimeError) as ctx:
                importlib.reload(fanficdownload)
            self.assertIn("requires Python 3.15 or newer", str(ctx.exception))

        # Reload with current Python version to restore module state
        importlib.reload(fanficdownload)


if __name__ == "__main__":
    unittest.main()
