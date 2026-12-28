import logging
import os
import re
import tempfile
import time
from parameterized import parameterized
import pickle
import unittest
from unittest.mock import patch, MagicMock
import multiprocessing as mp
import threading
from queue import Empty, Queue


from config.store import ConfigStore
from services import email_client
from services.email_client import EmailInfo
from services.email_watcher import email_watcher
from models.active_urls import ActiveUrlsDict
from models.fanfic_info import FanficInfo
from config import (
    EmailConfig,
)


def _subprocess_echo_email(email_info: EmailInfo, result_q) -> None:
    """Top-level helper for test_email_info_picklable_via_spawn_process.
    Must be module-level so it is importable by spawned child processes.
    """
    result_q.put({"email": email_info.email, "server": email_info.server})


class TestUrlIngester(unittest.TestCase):
    @parameterized.expand(
        [
            (
                "basic_config",
                "testuser",
                "test_password",
                "test_server",
                "test_mailbox",
                10,
            ),
            (
                "different_config",
                "anotheruser",
                "another_password",
                "another_server",
                "another_mailbox",
                20,
            ),
            (
                "minimal_config",
                "minimaluser",
                "min_pass",
                "min_server",
                "INBOX",
                5,
            ),
        ]
    )
    def test_email_info_init_basic(
        self, name, email, password, server, mailbox, sleep_time
    ):
        # Create EmailConfig directly
        email_config = EmailConfig(
            email=email,
            password=password,
            server=server,
            mailbox=mailbox,
            sleep_time=sleep_time,
        )

        email_info = EmailInfo(email_config, ConfigStore({}))

        self.assertEqual(email_info.email, email)
        self.assertEqual(email_info.password, password)
        self.assertEqual(email_info.server, server)
        self.assertEqual(email_info.mailbox, mailbox)
        self.assertEqual(email_info.sleep_time, sleep_time)

    @parameterized.expand(
        [
            ("no_sites_disabled", []),
            ("ffnet_disabled", ["fanfiction"]),
            ("multiple_sites_disabled", ["fanfiction", "archiveofourown"]),
        ]
    )
    def test_email_info_init_disabled_sites(self, name, disabled_sites):
        # Create EmailConfig directly with disabled_sites setting
        email_config = EmailConfig(
            email="testuser",
            password="test_password",
            server="test_server",
            disabled_sites=disabled_sites,
        )

        email_info = EmailInfo(email_config, ConfigStore({}))

        self.assertEqual(email_info.disabled_sites, disabled_sites)

    @parameterized.expand(
        [
            ("scenario_1", ["url1", "url2"]),
            ("scenario_2", ["url3", "url4", "url5"]),
            ("empty_urls", []),
        ]
    )
    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_get_urls(self, name, expected_urls, mock_get_urls_class):
        # Create EmailConfig directly
        email_config = EmailConfig(
            email="testuser",
            password="test_password",
            server="test_server",
            mailbox="test_mailbox",
            sleep_time=10,
        )

        # Setup mock URL return via the class instance
        mock_get_urls_class.return_value.get_urls_from_imap.return_value = expected_urls

        email_info = EmailInfo(email_config, ConfigStore({}))
        result = email_info.get_urls()

        self.assertEqual(result, set(expected_urls))
        mock_get_urls_class.return_value.get_urls_from_imap.assert_called_once()

    @patch("antibot.flaresolverr.recover_flaresolverr_crashes", return_value=1)
    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_get_urls_flaresolverr_tab_crash_recovery(
        self, mock_get_urls_class, mock_recover
    ):
        mock_instance = MagicMock()
        mock_get_urls_class.return_value = mock_instance
        mock_instance.get_urls_from_imap.side_effect = [
            RuntimeError(
                "HTTP Error 500: Error solving the challenge. Message: tab crashed"
            ),
            ["https://www.royalroad.com/fiction/123/story"],
        ]

        email_config = EmailConfig(
            email="testuser",
            password="test_password",
            server="test_server",
            mailbox="test_mailbox",
        )
        email_info = EmailInfo(email_config, ConfigStore({}))
        urls = email_info.get_urls()

        assert urls == {"https://www.royalroad.com/fiction/123/story"}
        mock_recover.assert_called_once()
        assert mock_instance.get_urls_from_imap.call_count == 2

    @patch("antibot.flaresolverr.recover_flaresolverr_crashes", return_value=1)
    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_get_urls_captures_swallowed_geturls_logger_error_and_recovers(
        self, mock_get_urls_class, mock_recover
    ):
        """When FanFicFare's get_urls_from_imap catches a cleanup_url exception internally
        and logs it to fanficfare.geturls logger without raising, EmailInfo.get_urls()
        must capture the logged error, log it via ff_logging.log_failure, reset
        saved_royalroad_adapter, trigger FlareSolverr recovery, and retry."""
        mock_instance = MagicMock()
        mock_instance.saved_royalroad_adapter = MagicMock()
        mock_get_urls_class.return_value = mock_instance

        call_count = 0

        def fake_get_urls_from_imap(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                logging.getLogger("fanficfare.geturls").error(
                    "Failed to read email content: FlareSolverr says: Error: The session doesn't exist."
                )
                return []
            return ["https://www.royalroad.com/fiction/39408/story"]

        mock_instance.get_urls_from_imap.side_effect = fake_get_urls_from_imap

        email_config = EmailConfig(
            email="testuser",
            password="test_password",
            server="test_server",
            mailbox="test_mailbox",
        )
        email_info = EmailInfo(email_config, ConfigStore({}))

        with patch("services.email_client.ff_logging.log_failure") as mock_log_failure:
            urls = email_info.get_urls()

        assert urls == {"https://www.royalroad.com/fiction/39408/story"}
        mock_recover.assert_called_once()
        assert mock_instance.get_urls_from_imap.call_count == 2
        assert mock_instance.saved_royalroad_adapter is None
        mock_log_failure.assert_called_once()
        assert "The session doesn't exist" in mock_log_failure.call_args[0][0]

    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_get_urls_resets_saved_royalroad_adapter_before_poll(
        self, mock_get_urls_class
    ):
        """EmailInfo.get_urls() resets saved_royalroad_adapter to None before each poll
        so stale/unauthenticated adapters or expired FlareSolverr sessions do not persist forever.
        """
        mock_instance = MagicMock()
        mock_instance.saved_royalroad_adapter = MagicMock(name="stale_rr_adapter")
        mock_get_urls_class.return_value = mock_instance

        observed_adapter_at_call = "not_checked"

        def fake_get_urls_from_imap(*args, **kwargs):
            nonlocal observed_adapter_at_call
            observed_adapter_at_call = mock_instance.saved_royalroad_adapter
            return ["https://www.royalroad.com/fiction/164248/story"]

        mock_instance.get_urls_from_imap.side_effect = fake_get_urls_from_imap

        email_config = EmailConfig(
            email="testuser",
            password="test_password",
            server="test_server",
            mailbox="test_mailbox",
        )
        email_info = EmailInfo(email_config, ConfigStore({}))
        urls = email_info.get_urls()

        assert urls == {"https://www.royalroad.com/fiction/164248/story"}
        assert observed_adapter_at_call is None

    @patch("antibot.flaresolverr.recover_flaresolverr_crashes", return_value=0)
    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_get_urls_clears_basic_cache_and_cookiejar_and_resets_mid_email_on_error(
        self, mock_get_urls_class, mock_recover
    ):
        """EmailInfo.get_urls() clears BasicCache and CookieJar before polling, resets
        saved_royalroad_adapter immediately when a MIME part logs an error, and retries
        even when recover_flaresolverr_crashes returns 0 (session already gone)."""
        mock_instance = MagicMock()
        mock_basic_cache = MagicMock()
        mock_basic_cache.basic_cache = {
            "https://www.royalroad.com/account/login": (b"stale_html", "url")
        }
        mock_cookiejar = MagicMock()
        mock_instance.configuration.get_basic_cache.return_value = mock_basic_cache
        mock_instance.configuration.get_cookiejar.return_value = mock_cookiejar
        mock_get_urls_class.return_value = mock_instance

        adapter_after_part1_error = "not_checked"
        cache_at_call1 = None
        call_count = 0

        def fake_get_urls_from_imap(*args, **kwargs):
            nonlocal call_count, adapter_after_part1_error, cache_at_call1
            call_count += 1
            if call_count == 1:
                cache_at_call1 = dict(mock_basic_cache.basic_cache)
                # Simulate geturls.py line 176 setting saved_royalroad_adapter before performLogin() fails
                mock_instance.saved_royalroad_adapter = MagicMock(
                    name="half_initialized_adapter"
                )
                logging.getLogger("fanficfare.geturls").error(
                    "Failed to read email content: FlareSolverr says: Error: The session doesn't exist."
                )
                # Immediately after logger.error in part 1 (text/plain), saved_royalroad_adapter must be None for part 2 (text/html)
                adapter_after_part1_error = mock_instance.saved_royalroad_adapter
                return []
            return ["https://www.royalroad.com/fiction/118891/story"]

        mock_instance.get_urls_from_imap.side_effect = fake_get_urls_from_imap

        email_config = EmailConfig(
            email="testuser",
            password="test_password",
            server="test_server",
            mailbox="test_mailbox",
        )
        email_info = EmailInfo(email_config, ConfigStore({}))
        urls = email_info.get_urls()

        assert urls == {"https://www.royalroad.com/fiction/118891/story"}
        assert cache_at_call1 == {}
        mock_cookiejar.clear.assert_called()
        assert adapter_after_part1_error is None
        assert mock_instance.get_urls_from_imap.call_count == 2

    @patch("antibot.flaresolverr.recover_flaresolverr_crashes", return_value=1)
    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_get_urls_recovers_on_silent_royalroad_tos_redirect(
        self, mock_get_urls_class, mock_recover
    ):
        """When Royal Road click-through silently redirects to /tos (HTTP 200, no exception),
        EmailInfo.get_urls() detects the failed click-through via fanficfare.geturls debug logs,
        logs a failure, recovers FlareSolverr, and retries."""
        mock_instance = MagicMock()
        mock_get_urls_class.return_value = mock_instance

        call_count = 0

        def fake_get_urls_from_imap(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            logger = logging.getLogger("fanficfare.geturls")
            if call_count == 1:
                logger.debug(
                    "Doing royalroad click through link workaround(https://email-click.royalroad.com/ls/click?upn=abc)"
                )
                logger.debug("Royalroad redirect to: https://www.royalroad.com/tos")
                return []
            logger.debug(
                "Doing royalroad click through link workaround(https://email-click.royalroad.com/ls/click?upn=abc)"
            )
            logger.debug(
                "Royalroad redirect to: https://www.royalroad.com/fiction/129182/story/chapter/1"
            )
            return ["https://www.royalroad.com/fiction/129182/story"]

        mock_instance.get_urls_from_imap.side_effect = fake_get_urls_from_imap

        email_config = EmailConfig(
            email="testuser",
            password="test_password",
            server="test_server",
            mailbox="test_mailbox",
        )
        email_info = EmailInfo(email_config, ConfigStore({}))

        with patch("services.email_client.ff_logging.log_failure") as mock_log_failure:
            urls = email_info.get_urls()

        assert urls == {"https://www.royalroad.com/fiction/129182/story"}
        mock_recover.assert_called_once()
        assert mock_instance.get_urls_from_imap.call_count == 2
        mock_log_failure.assert_called_once()
        assert "https://www.royalroad.com/tos" in mock_log_failure.call_args[0][0]

    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_get_urls_exception_handling(self, mock_get_urls_class):
        """Test that get_urls handles exceptions gracefully."""
        # Create EmailConfig directly
        email_config = EmailConfig(
            email="testuser",
            password="test_password",
            server="test_server",
            mailbox="test_mailbox",
            sleep_time=10,
        )

        # Setup mock to raise exception
        mock_get_urls_class.return_value.get_urls_from_imap.side_effect = Exception(
            "Connection failed"
        )

        email_info = EmailInfo(email_config, ConfigStore({}))

        with patch("services.email_client.ff_logging.log_failure") as mock_log_failure:
            result = email_info.get_urls()

        # Should return empty set on exception
        self.assertEqual(result, set())
        mock_log_failure.assert_called_once_with(
            "Failed to get URLs: Connection failed"
        )

    # ------------------------------------------------------------------
    # ini-path kwarg tests (FFF issue #1429)
    # ------------------------------------------------------------------

    @parameterized.expand(
        [
            ("both_paths", "/path/defaults.ini", "/path/personal.ini"),
            ("default_only", "/path/defaults.ini", None),
            ("personal_only", None, "/path/personal.ini"),
        ]
    )
    def test_email_info_init_stores_ini_paths(self, name, default_ini, personal_ini):
        """EmailInfo resolves the ini paths from ConfigStore."""
        store = ConfigStore({})
        if default_ini:
            store.update("calibre.default_ini", default_ini)
        if personal_ini:
            store.update("calibre.personal_ini", personal_ini)
        email_config = EmailConfig(
            email="testuser", password="pass", server="srv", mailbox="INBOX"
        )
        email_info = EmailInfo(email_config, config_store=store)
        self.assertEqual(
            email_info.default_ini, default_ini or store.get_resolved_default_ini()
        )
        self.assertEqual(email_info.personal_ini, personal_ini or "")

    def test_email_info_init_defaults_ini_paths_to_empty_string(self):
        """When no personal_ini set in ConfigStore, personal_ini defaults to empty string."""
        email_config = EmailConfig(
            email="testuser", password="pass", server="srv", mailbox="INBOX"
        )
        email_info = EmailInfo(email_config, ConfigStore({}))
        self.assertEqual(email_info.personal_ini, "")

    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_get_urls_without_ini_passes_none_to_geturls(
        self, mock_get_urls_class
    ):
        """Without ini paths configured in ConfigStore, GetURLs is constructed with config=None, get_config=None."""
        email_config = EmailConfig(
            email="testuser", password="pass", server="srv", mailbox="INBOX"
        )
        mock_get_urls_class.return_value.get_urls_from_imap.return_value = []
        store = ConfigStore({})
        email_info = EmailInfo(email_config, config_store=store)
        email_info.get_urls()
        mock_get_urls_class.assert_called_once_with(config=None, get_config=None)

    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_get_urls_with_ini_passes_get_config_to_geturls(
        self, mock_get_urls_class
    ):
        """With ini paths in ConfigStore, get_urls builds a get_config callable and passes it to GetURLs."""
        email_config = EmailConfig(
            email="testuser", password="pass", server="srv", mailbox="INBOX"
        )
        mock_get_urls_class.return_value.get_urls_from_imap.return_value = []

        store = ConfigStore({})
        store.update("calibre.default_ini", "/a/defaults.ini")
        store.update("calibre.personal_ini", "/a/personal.ini")

        email_info = EmailInfo(email_config, config_store=store)
        email_info.get_urls()

        # GetURLs constructed with both config= and get_config= populated
        mock_get_urls_class.assert_called_once_with(
            config=mock_get_urls_class.call_args[1]["config"],
            get_config=store.get_fff_configuration,
        )

    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_get_urls_rebuilds_on_ini_change(self, mock_get_urls_class):
        """GetURLs is rebuilt when ini files have been modified since last build."""
        email_config = EmailConfig(
            email="testuser", password="pass", server="srv", mailbox="INBOX"
        )
        mock_get_urls_class.return_value.get_urls_from_imap.return_value = []

        store = ConfigStore({})
        store.update("calibre.default_ini", "/a/defaults.ini")
        store.update("calibre.personal_ini", "/a/personal.ini")

        with patch("services.email_client.os.path.getmtime") as mock_mtime:
            # First call (during __init__ -> _build_geturls): mtime = 1.0
            mock_mtime.return_value = 1.0
            email_info = EmailInfo(email_config, config_store=store)
            assert mock_get_urls_class.call_count == 1

            # ini file changes between polls
            mock_mtime.return_value = 2.0
            email_info.get_urls()

        # GetURLs must have been rebuilt once more for the changed ini
        assert mock_get_urls_class.call_count == 2

    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_get_urls_rebuilds_only_on_content_change(
        self, mock_get_urls_class
    ):
        """Touching INI mtime without modifying content does not rebuild; modifying content does rebuild."""
        email_config = EmailConfig(
            email="testuser", password="pass", server="srv", mailbox="INBOX"
        )
        mock_get_urls_class.return_value.get_urls_from_imap.return_value = []

        with tempfile.TemporaryDirectory() as tmp_dir:
            p_ini = os.path.join(tmp_dir, "personal.ini")
            with open(p_ini, "w", encoding="utf-8") as f:
                f.write("[defaults]\nuser_agent: test\n")

            store = ConfigStore({})
            store.update("calibre.personal_ini", p_ini)

            email_info = EmailInfo(email_config, config_store=store)
            self.assertEqual(mock_get_urls_class.call_count, 1)

            # Touch the file to change mtime, but leave content identical
            new_mtime = time.time() + 500
            os.utime(p_ini, (new_mtime, new_mtime))
            email_info.get_urls()

            # Must NOT rebuild because content hash is identical
            self.assertEqual(mock_get_urls_class.call_count, 1)

            # Now modify content
            with open(p_ini, "w", encoding="utf-8") as f:
                f.write("[defaults]\nuser_agent: changed\n")

            # Reset cache if needed or let cached reader see mtime/size change
            newer_mtime = time.time() + 1000
            os.utime(p_ini, (newer_mtime, newer_mtime))
            email_info.get_urls()

            # Must rebuild because content actually changed
            self.assertEqual(mock_get_urls_class.call_count, 2)

    # ------------------------------------------------------------------
    # imap_idle attribute tests
    # ------------------------------------------------------------------

    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_init_imap_idle_defaults_false(self, _):
        """imap_idle defaults to False on EmailInfo when not set in config."""
        email_config = EmailConfig(email="u", password="p", server="s")
        email_info = EmailInfo(email_config, ConfigStore({}))
        self.assertFalse(email_info.imap_idle)

    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_init_imap_idle_true(self, _):
        """imap_idle is True on EmailInfo when enabled in config."""
        email_config = EmailConfig(email="u", password="p", server="s", imap_idle=True)
        email_info = EmailInfo(email_config, ConfigStore({}))
        self.assertTrue(email_info.imap_idle)

    def test_email_config_imap_idle_field_default_false(self):
        """EmailConfig.imap_idle defaults to False for backward compatibility."""
        config = EmailConfig(email="u", password="p", server="s")
        self.assertFalse(config.imap_idle)

    def test_email_config_imap_idle_field_accepts_true(self):
        """EmailConfig.imap_idle accepts True."""
        config = EmailConfig(email="u", password="p", server="s", imap_idle=True)
        self.assertTrue(config.imap_idle)

    # ------------------------------------------------------------------
    # Pickle / multiprocessing regression (Python 3.15 forkserver fix)
    # EmailInfo._geturls held a non-picklable closure; these tests guard
    # against regressions that would break forkserver / spawn start methods.
    # ------------------------------------------------------------------

    def test_email_info_getstate_excludes_geturls(self):
        """__getstate__ must omit _geturls and _geturls_ini_mtime."""
        email_config = EmailConfig(email="u", password="p", server="s", mailbox="INBOX")
        ei = EmailInfo(email_config, ConfigStore({}))
        state = ei.__getstate__()
        self.assertNotIn("_geturls", state)
        self.assertNotIn("_geturls_ini_mtime", state)

    def test_email_info_getstate_includes_all_config_fields(self):
        """__getstate__ retains every field needed to reconstruct EmailInfo."""
        email_config = EmailConfig(
            email="u",
            password="p",
            server="s",
            mailbox="INBOX",
            sleep_time=30,
            imap_idle=True,
            disabled_sites=["fanfiction"],
        )
        store = ConfigStore({})
        store.update("calibre.default_ini", "/d.ini")
        store.update("calibre.personal_ini", "/p.ini")
        ei = EmailInfo(email_config, config_store=store)
        state = ei.__getstate__()
        for field in (
            "email",
            "password",
            "server",
            "mailbox",
            "sleep_time",
            "imap_idle",
            "disabled_sites",
            "config_store",
        ):
            self.assertIn(
                field, state, msg=f"Field '{field}' missing from __getstate__"
            )

    def test_email_info_setstate_rebuilds_geturls(self):
        """__setstate__ reconstructs _geturls without calling __init__."""
        email_config = EmailConfig(email="u", password="p", server="s", mailbox="INBOX")
        ei = EmailInfo(email_config, ConfigStore({}))
        state = ei.__getstate__()

        ei2 = object.__new__(EmailInfo)  # bypass __init__
        ei2.__setstate__(state)

        self.assertIsNotNone(ei2._geturls)
        self.assertEqual(ei2.email, "u")
        self.assertEqual(ei2.server, "s")

    def test_email_info_pickle_roundtrip_no_ini(self):
        """EmailInfo with no ini paths survives pickle.dumps / pickle.loads."""
        email_config = EmailConfig(
            email="u", password="p", server="s", mailbox="INBOX", sleep_time=15
        )
        ei = EmailInfo(email_config, ConfigStore({}))
        ei2 = pickle.loads(pickle.dumps(ei))
        self.assertEqual(ei2.email, "u")
        self.assertEqual(ei2.server, "s")
        self.assertEqual(ei2.sleep_time, 15)
        self.assertIsNotNone(ei2._geturls)

    @patch("services.email_client.geturls.GetURLs")
    def test_email_info_pickle_roundtrip_with_closure(self, mock_geturls):
        """EmailInfo whose _geturls was built from a closure must be picklable.

        This is the direct regression test: before the __getstate__ fix,
        pickle.dumps raised PicklingError because the closure returned by
        _make_fff_get_configuration cannot be serialised.
        """
        mock_geturls.return_value = MagicMock()

        email_config = EmailConfig(email="u", password="p", server="s", mailbox="INBOX")
        store = ConfigStore({})
        store.update("calibre.default_ini", "/d/defaults.ini")
        store.update("calibre.personal_ini", "/p/personal.ini")
        ei = EmailInfo(email_config, config_store=store)

        # Must not raise, even though _geturls holds an unpicklable closure.
        ei2 = pickle.loads(pickle.dumps(ei))
        self.assertEqual(ei2.email, "u")
        self.assertEqual(ei2.default_ini, "/d/defaults.ini")
        self.assertIsNotNone(ei2._geturls)

    def test_email_info_picklable_via_spawn_process(self):
        """EmailInfo must be passable as a Process arg under the 'spawn' start method.

        Regression test for the Python 3.15 forkserver / spawn PicklingError.
        Uses an explicit 'spawn' context so this test catches regressions even
        when the test suite runs with the default 'fork' start method.
        """
        ctx = mp.get_context("spawn")
        email_config = EmailConfig(email="u", password="p", server="s", mailbox="INBOX")
        ei = EmailInfo(email_config, ConfigStore({}))
        result_q = ctx.Queue()
        p = ctx.Process(target=_subprocess_echo_email, args=(ei, result_q))
        p.start()
        p.join(timeout=30)
        self.assertEqual(p.exitcode, 0, "Spawned subprocess exited non-zero")
        result = result_q.get(timeout=5.0)
        self.assertEqual(result["email"], "u")
        self.assertEqual(result["server"], "s")


class TestMakeFffGetConfiguration(unittest.TestCase):
    """Tests for _make_fff_get_configuration (FFF issue #1429 compatibility)."""

    def _call(
        self,
        url,
        store=None,
        sections=None,
    ):
        """Helper: patch FFF internals, invoke the factory, call the inner fn."""
        sections = sections or ["www.royalroad.com", "test1.com"]
        store = store if store is not None else ConfigStore({})

        with (
            patch(
                "fanficfare.adapters.getConfigSectionsFor", return_value=sections
            ) as mock_secs,
            patch("fanficfare.configurable.Configuration") as mock_cfg_cls,
        ):
            mock_cfg = MagicMock()
            mock_cfg_cls.return_value = mock_cfg
            fn = store.get_fff_get_configuration_callable()
            result = fn(url)
            return result, mock_secs, mock_cfg_cls, mock_cfg

    def test_returns_callable(self):
        """Factory always returns a callable regardless of store value."""
        fn = ConfigStore({}).get_fff_get_configuration_callable()
        self.assertTrue(callable(fn))

    def test_callable_uses_sections_from_url(self):
        """get_configuration calls getConfigSectionsFor with the URL."""
        url = "https://www.royalroad.com/fiction/123/test"
        result, mock_secs, mock_cfg_cls, mock_cfg = self._call(
            url, sections=["www.royalroad.com", "test1.com"]
        )
        mock_secs.assert_called_once_with(url)
        mock_cfg_cls.assert_called_once_with(["www.royalroad.com", "test1.com"], "EPUB")
        self.assertIs(result, mock_cfg)

    def test_callable_falls_back_on_unknown_url(self):
        """When getConfigSectionsFor raises, falls back to ['test1.com']."""
        url = "https://not-a-fanfic-site.example.com/story/123"
        with (
            patch(
                "fanficfare.adapters.getConfigSectionsFor",
                side_effect=Exception("UnknownSite"),
            ),
            patch("fanficfare.configurable.Configuration") as mock_cfg_cls,
        ):
            mock_cfg_cls.return_value = MagicMock()
            fn = ConfigStore({}).get_fff_get_configuration_callable()
            fn(url)
        mock_cfg_cls.assert_called_once_with(["test1.com"], "EPUB")

    def test_callable_loads_both_ini_files_when_present(self):
        """Both ini paths configured in ConfigStore are read when both files exist."""
        store = ConfigStore({})
        store.update("calibre.default_ini", "/d/defaults.ini")
        store.update("calibre.personal_ini", "/d/personal.ini")

        with (
            patch(
                "fanficfare.adapters.getConfigSectionsFor", return_value=["test1.com"]
            ),
            patch("fanficfare.configurable.Configuration") as mock_cfg_cls,
            patch("os.path.isfile", return_value=True),
        ):
            mock_cfg = MagicMock()
            mock_cfg_cls.return_value = mock_cfg
            fn = store.get_fff_get_configuration_callable()
            fn("https://www.royalroad.com/fiction/1/t")
            mock_cfg.read.assert_called_once_with(
                ["/d/defaults.ini", "/d/personal.ini"]
            )

    def test_callable_skips_missing_ini_files(self):
        """config.read is never called when neither ini file exists on disk."""
        store = ConfigStore({})
        store.update("calibre.default_ini", "/missing/defaults.ini")
        store.update("calibre.personal_ini", "/missing/personal.ini")

        with (
            patch(
                "fanficfare.adapters.getConfigSectionsFor", return_value=["test1.com"]
            ),
            patch("fanficfare.configurable.Configuration") as mock_cfg_cls,
            patch("os.path.isfile", return_value=False),
        ):
            mock_cfg = MagicMock()
            mock_cfg_cls.return_value = mock_cfg
            fn = store.get_fff_get_configuration_callable()
            fn("https://www.royalroad.com/fiction/1/t")
            mock_cfg.read.assert_not_called()

    def test_callable_loads_only_personal_ini_when_default_missing(self):
        """Only the personal.ini is loaded when the defaults file does not exist."""
        store = ConfigStore({})
        store.update("calibre.default_ini", "/missing/defaults.ini")
        store.update("calibre.personal_ini", "/exists/personal.ini")

        with (
            patch(
                "fanficfare.adapters.getConfigSectionsFor", return_value=["test1.com"]
            ),
            patch("fanficfare.configurable.Configuration") as mock_cfg_cls,
            patch("os.path.isfile", side_effect=lambda p: p == "/exists/personal.ini"),
        ):
            mock_cfg = MagicMock()
            mock_cfg_cls.return_value = mock_cfg
            fn = store.get_fff_get_configuration_callable()
            fn("https://www.royalroad.com/fiction/1/t")
            mock_cfg.read.assert_called_once_with(["/exists/personal.ini"])

    def test_callable_handles_empty_config_store(self):
        """An empty ConfigStore skips config.read when no ini files exist."""
        store = ConfigStore({})
        with (
            patch(
                "fanficfare.adapters.getConfigSectionsFor", return_value=["test1.com"]
            ),
            patch("fanficfare.configurable.Configuration") as mock_cfg_cls,
            patch("os.path.isfile", return_value=False),
        ):
            mock_cfg = MagicMock()
            mock_cfg_cls.return_value = mock_cfg
            fn = store.get_fff_get_configuration_callable()
            fn("https://www.royalroad.com/fiction/1/t")
            mock_cfg.read.assert_not_called()


class TestIsEmailIngestEnabled(unittest.TestCase):
    """Tests for the shared is_email_ingest_enabled helper (email_watcher + IDLE loop)."""

    def test_missing_key_defaults_to_enabled(self):
        """An empty ConfigStore (key never set) behaves as enabled."""
        self.assertTrue(email_client.is_email_ingest_enabled(ConfigStore({})))

    def test_none_store_defaults_to_enabled(self):
        """A missing ConfigStore reference behaves as enabled."""
        self.assertTrue(email_client.is_email_ingest_enabled(None))

    def test_false_value_disables(self):
        """email.enabled=False disables ingest."""
        store = ConfigStore({"email.enabled": False})
        self.assertFalse(email_client.is_email_ingest_enabled(store))

    def test_true_value_enables(self):
        """email.enabled=True enables ingest."""
        store = ConfigStore({"email.enabled": True})
        self.assertTrue(email_client.is_email_ingest_enabled(store))

    def test_non_bool_value_defaults_to_enabled(self):
        """Non-bool values (corrupt store entry) fall back to enabled."""
        store = ConfigStore({})
        store.update("email.enabled", "yes")
        self.assertTrue(email_client.is_email_ingest_enabled(store))


class TestEmailWatcher(unittest.TestCase):
    """Test the email_watcher main loop function."""

    def setUp(self):
        """Set up common test fixtures."""
        self.mock_email_info = MagicMock()
        self.mock_email_info.sleep_time = 0  # Zero sleep for fast testing
        self.mock_email_info.disabled_sites = []
        self.mock_email_info.imap_idle = False  # default to polling in existing tests

        self.mock_notification_info = MagicMock()

        self.ingress_queue = mp.Queue()
        self.check_emails_event = threading.Event()

        # Mock URL parsers for testing
        self.mock_url_parsers = {
            "fanfiction": (MagicMock(), "https://www.fanfiction.net/s/"),
            "archiveofourown": (MagicMock(), "https://archiveofourown.org/works/"),
            "other": (MagicMock(), ""),
        }

    def tearDown(self):
        self.ingress_queue.close()
        self.ingress_queue.join_thread()

    def assert_ingress_has_item(self, expected_fanfic=None, timeout=1.0):
        """Assert that ingress queue has an item within timeout.

        Args:
            expected_fanfic (FanficInfo, optional): Expected fanfic object to compare
            timeout (float): Maximum time to wait for queue to have items

        Returns:
            FanficInfo: The retrieved fanfic object
        """
        try:
            retrieved_fanfic = self.ingress_queue.get(timeout=timeout)
        except Empty as exc:
            self.fail(f"Ingress queue did not contain an item within {timeout}s: {exc}")

        if expected_fanfic is not None:
            self.assertEqual(
                retrieved_fanfic,
                expected_fanfic,
                "Retrieved fanfic should equal expected fanfic",
            )
        return retrieved_fanfic

    def assert_ingress_empty(self):
        """Assert ingress queue is empty without relying on queue.empty()."""
        try:
            unexpected = self.ingress_queue.get_nowait()
            self.fail(f"Expected empty ingress queue, but found item: {unexpected}")
        except Empty:
            # Expected success path: queue had no pending items.
            pass

    @patch("services.email_watcher.time.sleep")
    @patch("services.email_watcher.regex_parsing.generate_FanficInfo_from_url")
    @patch("services.email_watcher.ff_logging.log")
    def test_email_watcher_processes_urls(
        self, mock_log, mock_generate_fanfic, mock_sleep
    ):
        """Test that email_watcher processes URLs and routes them to queues."""
        # Setup mock to return URLs then stop after one iteration
        self.mock_email_info.get_urls.side_effect = [
            ["https://www.fanfiction.net/s/12345/1/Test-Story"],
            KeyboardInterrupt(),  # Stop the infinite loop
        ]

        # Setup fanfic generation
        mock_fanfic = FanficInfo(
            site="fanfiction", url="https://www.fanfiction.net/s/12345/1/Test-Story"
        )
        mock_generate_fanfic.return_value = mock_fanfic

        # Run email_watcher until KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            email_watcher(
                self.mock_email_info,
                self.mock_notification_info,
                self.ingress_queue,
                self.mock_url_parsers,
                {},
                False,
                threading.Event(),
                MagicMock(),
                ConfigStore({}),
                self.check_emails_event,
            )

        # Verify URL was processed
        mock_generate_fanfic.assert_called_once_with(
            "https://www.fanfiction.net/s/12345/1/Test-Story", self.mock_url_parsers
        )

        # Verify logging
        # Verify logging
        mock_log.assert_called_once_with(
            f"Adding {mock_fanfic.url} to the ingestion queue (Site: {mock_fanfic.site})"
        )

        # Verify fanfic was added to ingress queue
        self.assert_ingress_has_item(mock_fanfic)

    @patch("services.email_watcher.time.sleep")
    @patch("services.email_watcher.regex_parsing.generate_FanficInfo_from_url")
    @patch("services.email_watcher.ff_logging.log")
    def test_email_watcher_marks_fanfics_from_email(
        self, mock_log, mock_generate_fanfic, mock_sleep
    ):
        """URLs ingested from email are tagged so update_only mode can filter them."""
        self.mock_email_info.get_urls.side_effect = [
            ["https://www.fanfiction.net/s/12345/1/Test-Story"],
            KeyboardInterrupt(),
        ]
        fanfic = FanficInfo(
            site="fanfiction", url="https://www.fanfiction.net/s/12345/1/Test-Story"
        )
        self.assertFalse(fanfic.from_email)
        mock_generate_fanfic.return_value = fanfic

        with self.assertRaises(KeyboardInterrupt):
            email_watcher(
                self.mock_email_info,
                self.mock_notification_info,
                self.ingress_queue,
                self.mock_url_parsers,
                {},
                False,
                threading.Event(),
                MagicMock(),
                ConfigStore({}),
                self.check_emails_event,
            )

        queued = self.assert_ingress_has_item(fanfic)
        self.assertTrue(queued.from_email)

    @patch("services.email_watcher.time.sleep")
    @patch("services.email_watcher.regex_parsing.generate_FanficInfo_from_url")
    def test_email_watcher_disabled_sites_notification_only(
        self, mock_generate_fanfic, mock_sleep
    ):
        """Test that disabled site URLs only send notifications when site is in disabled_sites."""
        # Enable FFNet disable mode by adding it to disabled_sites
        self.mock_email_info.disabled_sites = ["fanfiction"]
        self.mock_email_info.get_urls.side_effect = [
            ["https://www.fanfiction.net/s/12345/1/Test-Story"],
            KeyboardInterrupt(),  # Stop the infinite loop
        ]

        # Setup fanfic generation for FFNet
        mock_fanfic = FanficInfo(
            site="fanfiction", url="https://www.fanfiction.net/s/12345/1/Test-Story"
        )
        mock_generate_fanfic.return_value = mock_fanfic

        # Run email_watcher until KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            email_watcher(
                self.mock_email_info,
                self.mock_notification_info,
                self.ingress_queue,
                self.mock_url_parsers,
                {},
                False,
                threading.Event(),
                MagicMock(),
                ConfigStore({}),
                self.check_emails_event,
            )

        # Verify notification was sent
        self.mock_notification_info.send_notification.assert_called_once_with(
            "New Fanfiction Download", mock_fanfic.url, mock_fanfic.site
        )

        # Verify fanfic was NOT added to ingress queue
        self.assert_ingress_empty()

    @patch("services.email_watcher.time.sleep")
    @patch("services.email_watcher.regex_parsing.generate_FanficInfo_from_url")
    @patch("services.email_watcher.ff_logging.log")
    def test_email_watcher_multiple_sites(
        self, mock_log, mock_generate_fanfic, mock_sleep
    ):
        """Test that email_watcher routes different sites to appropriate queues."""
        # Setup mock to return URLs from different sites
        self.mock_email_info.get_urls.side_effect = [
            [
                "https://www.fanfiction.net/s/12345/1/FFNet-Story",
                "https://archiveofourown.org/works/67890",
                "https://unknown-site.com/story/999",
            ],
            KeyboardInterrupt(),  # Stop the infinite loop
        ]

        # Setup fanfic generation for different sites
        fanfics = [
            FanficInfo(
                site="fanfiction",
                url="https://www.fanfiction.net/s/12345/1/FFNet-Story",
            ),
            FanficInfo(
                site="archiveofourown",
                url="https://archiveofourown.org/works/67890",
            ),
            FanficInfo(site="other", url="https://unknown-site.com/story/999"),
        ]
        mock_generate_fanfic.side_effect = fanfics

        # Run email_watcher until KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            email_watcher(
                self.mock_email_info,
                self.mock_notification_info,
                self.ingress_queue,
                self.mock_url_parsers,
                {},
                False,
                threading.Event(),
                MagicMock(),
                ConfigStore({}),
                self.check_emails_event,
            )

        # Verify each fanfic was added to the ingress queue (order may vary)
        captured_sites = set()
        for _ in range(3):
            captured_sites.add(self.assert_ingress_has_item().site)

        self.assertEqual(captured_sites, {"fanfiction", "archiveofourown", "other"})

        # Verify logging happened for each fanfic
        self.assertEqual(mock_log.call_count, 3)

    @patch("services.email_watcher.time.sleep")
    def test_email_watcher_empty_urls_cycle(self, mock_sleep):
        """Test that email_watcher handles empty URL responses gracefully."""
        # Setup mock to return empty URLs then stop
        self.mock_email_info.get_urls.side_effect = [
            [],  # No URLs found
            KeyboardInterrupt(),  # Stop the infinite loop
        ]

        # Run email_watcher until KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            email_watcher(
                self.mock_email_info,
                self.mock_notification_info,
                self.ingress_queue,
                self.mock_url_parsers,
                {},
                False,
                threading.Event(),
                MagicMock(),
                ConfigStore({}),
                self.check_emails_event,
            )

        # Verify ingress queue remain empty
        self.assert_ingress_empty()

        # Verify no notifications were sent
        self.mock_notification_info.send_notification.assert_not_called()

    def test_email_watcher_sleep_timing(self):
        """Test that email_watcher waits on shutdown_event for the configured sleep_time duration."""
        custom_sleep_time = 42
        self.mock_email_info.sleep_time = custom_sleep_time
        self.mock_email_info.get_urls.return_value = []
        mock_shutdown_event = MagicMock(spec=threading.Event)
        mock_shutdown_event.is_set.side_effect = [False, False, True]
        mock_shutdown_event.wait.return_value = True

        email_watcher(
            self.mock_email_info,
            self.mock_notification_info,
            self.ingress_queue,
            self.mock_url_parsers,
            {},
            False,
            mock_shutdown_event,
            MagicMock(),
            ConfigStore({}),
            self.check_emails_event,
        )

        # Verify shutdown_event.wait was called with 1.0s slice
        mock_shutdown_event.wait.assert_called_with(timeout=1.0)

    @patch("services.email_watcher.time.sleep")
    @patch("services.email_watcher.regex_parsing.generate_FanficInfo_from_url")
    def test_email_watcher_uses_idle_wait_when_imap_idle_enabled(
        self, mock_generate_fanfic, mock_sleep
    ):
        """When imap_idle=True, email_watcher calls _idle_wait_for_notification instead of sleep."""
        self.mock_email_info.imap_idle = True
        # _idle_wait_for_notification returns True (new mail available)
        self.mock_email_info._idle_wait_for_notification.return_value = True
        self.mock_email_info.get_urls.side_effect = [
            [],  # First iteration: no URLs
            KeyboardInterrupt(),  # Stop the loop
        ]

        with self.assertRaises(KeyboardInterrupt):
            email_watcher(
                self.mock_email_info,
                self.mock_notification_info,
                self.ingress_queue,
                self.mock_url_parsers,
                {},
                False,
                threading.Event(),
                MagicMock(),
                ConfigStore({}),
                self.check_emails_event,
            )

        self.mock_email_info._idle_wait_for_notification.assert_called_once()
        mock_sleep.assert_not_called()

    def test_email_watcher_idle_shutdown_signal_breaks_loop(self):
        """When _idle_wait_for_notification returns False, the loop exits cleanly."""
        self.mock_email_info.imap_idle = True
        self.mock_email_info.get_urls.return_value = []
        # Returning False from IDLE wait means shutdown was signalled
        self.mock_email_info._idle_wait_for_notification.return_value = False

        shutdown_event = threading.Event()
        email_watcher(
            self.mock_email_info,
            self.mock_notification_info,
            self.ingress_queue,
            self.mock_url_parsers,
            {},
            False,
            shutdown_event,
            MagicMock(),
            ConfigStore({}),
            self.check_emails_event,
        )

        self.mock_email_info._idle_wait_for_notification.assert_called_once_with(
            shutdown_event, self.check_emails_event
        )

    def test_email_watcher_manual_check_event(self):
        """When check_emails_event is set, it is cleared, and email_check is recorded with trigger='manual'."""
        self.mock_email_info.get_urls.side_effect = [
            [],
            KeyboardInterrupt(),
        ]
        mock_recorder = MagicMock()
        check_emails_event = threading.Event()
        check_emails_event.set()

        with self.assertRaises(KeyboardInterrupt):
            email_watcher(
                self.mock_email_info,
                self.mock_notification_info,
                self.ingress_queue,
                self.mock_url_parsers,
                {},
                False,
                threading.Event(),
                mock_recorder,
                ConfigStore({}),
                check_emails_event,
            )

        self.assertFalse(check_emails_event.is_set())
        mock_recorder.record_email_check.assert_called_once_with(
            urls_found=0,
            urls_new=0,
            urls_duplicate=0,
            urls_disabled_site=0,
            trigger="manual",
        )

    # ------------------------------------------------------------------
    # Hot-reloadable email.enabled toggle (issue #208)
    # ------------------------------------------------------------------

    def test_email_watcher_parks_when_email_ingest_disabled(self):
        """When email.enabled is False the watcher never polls the mailbox,
        but it must stay alive: a dead thread trips the supervisor watchdog."""
        store = ConfigStore({"email.enabled": False})
        mock_shutdown = MagicMock(spec=threading.Event)
        mock_shutdown.is_set.return_value = False
        wait_calls = []

        def fake_wait(timeout=None):
            wait_calls.append(timeout)
            return len(wait_calls) >= 3

        mock_shutdown.wait.side_effect = fake_wait
        mock_recorder = MagicMock()
        # Current (unfixed) behavior crashes through the check phase; the
        # parked watcher must never reach get_urls at all.
        self.mock_email_info.get_urls.side_effect = KeyboardInterrupt()

        try:
            email_watcher(
                self.mock_email_info,
                self.mock_notification_info,
                self.ingress_queue,
                self.mock_url_parsers,
                {},
                False,
                mock_shutdown,
                mock_recorder,
                store,
                self.check_emails_event,
            )
        except KeyboardInterrupt:
            pass

        self.mock_email_info.get_urls.assert_not_called()
        mock_recorder.record_email_check.assert_not_called()
        self.assertEqual(len(wait_calls), 3)
        self.assertTrue(all(t and t > 0 for t in wait_calls))

    def test_email_watcher_parked_watcher_discards_pending_manual_check(self):
        """A manual check request that arrives while disabled is discarded,
        not processed and mislabeled on the next enabled cycle."""
        store = ConfigStore({"email.enabled": False})
        check_emails_event = threading.Event()
        check_emails_event.set()
        mock_shutdown = MagicMock(spec=threading.Event)
        mock_shutdown.is_set.return_value = False

        def fake_wait(timeout=None):
            return True

        mock_shutdown.wait.side_effect = fake_wait
        mock_recorder = MagicMock()
        self.mock_email_info.get_urls.side_effect = KeyboardInterrupt()

        with patch("services.email_watcher.ff_logging.log") as mock_log:
            try:
                email_watcher(
                    self.mock_email_info,
                    self.mock_notification_info,
                    self.ingress_queue,
                    self.mock_url_parsers,
                    {},
                    False,
                    mock_shutdown,
                    mock_recorder,
                    store,
                    check_emails_event,
                )
            except KeyboardInterrupt:
                pass

        self.assertFalse(check_emails_event.is_set())
        mock_recorder.record_email_check.assert_not_called()
        messages = [str(call.args[0]) for call in mock_log.call_args_list]
        self.assertFalse(any("manual email check" in m for m in messages))
        self.assertTrue(any("disabled" in m for m in messages))

    def test_email_watcher_resumes_when_email_ingest_reenabled(self):
        """Flipping email.enabled back to True resumes checking without a restart."""
        store = ConfigStore({"email.enabled": False})
        mock_shutdown = MagicMock(spec=threading.Event)
        mock_shutdown.is_set.return_value = False
        wait_calls = []

        def fake_wait(timeout=None):
            wait_calls.append(timeout)
            if len(wait_calls) == 1:
                store.update("email.enabled", True)  # hot re-enable while parked
            return len(wait_calls) >= 2

        mock_shutdown.wait.side_effect = fake_wait
        self.mock_email_info.get_urls.side_effect = [[], KeyboardInterrupt()]
        mock_recorder = MagicMock()

        try:
            email_watcher(
                self.mock_email_info,
                self.mock_notification_info,
                self.ingress_queue,
                self.mock_url_parsers,
                {},
                False,
                mock_shutdown,
                mock_recorder,
                store,
                self.check_emails_event,
            )
        except KeyboardInterrupt:
            pass

        # The watcher parked once (while disabled), then ran exactly one check
        # cycle after re-enabling — the KI terminator call performs no check.
        self.assertEqual(len(wait_calls), 1)
        self.mock_email_info.get_urls.assert_called()
        mock_recorder.record_email_check.assert_called_once()

    def test_email_watcher_poll_wait_breaks_when_disabled_mid_sleep(self):
        """A long sleep_time poll wait must not delay parking: the wait loop
        re-checks the toggle every second and drops to the parked state."""
        store = ConfigStore({"email.enabled": True})
        self.mock_email_info.sleep_time = 42
        mock_shutdown = MagicMock(spec=threading.Event)
        mock_shutdown.is_set.return_value = False
        wait_calls = []

        def fake_wait(timeout=None):
            wait_calls.append(timeout)
            if len(wait_calls) == 1:
                store.update("email.enabled", False)  # disable during the sleep
            return any(t >= 2 for t in wait_calls)  # stop once parked

        mock_shutdown.wait.side_effect = fake_wait
        self.mock_email_info.get_urls.side_effect = [[], KeyboardInterrupt()]
        mock_recorder = MagicMock()

        try:
            email_watcher(
                self.mock_email_info,
                self.mock_notification_info,
                self.ingress_queue,
                self.mock_url_parsers,
                {},
                False,
                mock_shutdown,
                mock_recorder,
                store,
                self.check_emails_event,
            )
        except KeyboardInterrupt:
            pass

        # One 1s poll-wait slice, then one park wait — no further slices.
        self.assertEqual(len(wait_calls), 2)
        self.assertLess(wait_calls[0], wait_calls[1])
        self.mock_email_info.get_urls.assert_called_once()
        mock_recorder.record_email_check.assert_called_once()


class TestEmailInfoIdleWait(unittest.TestCase):
    """Tests for EmailInfo._idle_wait_for_notification (IMAP IDLE mode)."""

    def _make_email_info(self):
        email_config = EmailConfig(
            email="testuser",
            password="test_password",
            server="imap.example.com",
            mailbox="INBOX",
            imap_idle=True,
        )
        with patch("services.email_client.geturls.GetURLs"):
            return EmailInfo(email_config, ConfigStore({}))

    def _setup_mock_conn(self, mock_cls):
        mock_conn = mock_cls.return_value.__enter__.return_value
        mock_conn.search.return_value = []
        return mock_conn

    @patch("imapclient.IMAPClient")
    def test_returns_true_when_unseen_messages_exist_before_idle(self, mock_cls):
        """If unread messages exist in mailbox upon connection, returns True immediately without entering IDLE."""
        mock_conn = mock_cls.return_value.__enter__.return_value
        mock_conn.search.return_value = [101]

        result = self._make_email_info()._idle_wait_for_notification(
            threading.Event(), threading.Event()
        )

        self.assertTrue(result)
        mock_conn.search.assert_called_once_with("UNSEEN")
        mock_conn.idle.assert_not_called()

    @patch("imapclient.IMAPClient")
    def test_returns_true_on_exists_notification(self, mock_cls):
        """EXISTS response triggers return True so get_urls() is called."""
        mock_conn = self._setup_mock_conn(mock_cls)
        mock_conn.idle_check.return_value = [(12, b"EXISTS")]

        result = self._make_email_info()._idle_wait_for_notification(
            threading.Event(), threading.Event()
        )

        self.assertTrue(result)
        mock_conn.idle.assert_called_once()
        mock_conn.idle_done.assert_called_once()

    @patch("imapclient.IMAPClient")
    def test_returns_true_on_recent_notification(self, mock_cls):
        """RECENT response also triggers return True."""
        mock_conn = self._setup_mock_conn(mock_cls)
        mock_conn.idle_check.return_value = [(5, b"RECENT")]

        result = self._make_email_info()._idle_wait_for_notification(
            threading.Event(), threading.Event()
        )

        self.assertTrue(result)

    @patch("imapclient.IMAPClient")
    def test_returns_true_on_check_emails_event(self, mock_cls):
        """check_emails_event set during IDLE check triggers return True."""
        mock_conn = self._setup_mock_conn(mock_cls)
        check_emails_event = threading.Event()
        check_emails_event.set()

        result = self._make_email_info()._idle_wait_for_notification(
            threading.Event(), check_emails_event
        )

        self.assertTrue(result)
        mock_conn.idle.assert_called_once()
        mock_conn.idle_done.assert_called_once()

    @patch("imapclient.IMAPClient")
    def test_returns_false_on_shutdown_before_idle_check(self, mock_cls):
        """Shutdown event set before idle_check causes immediate False return."""
        shutdown_event = threading.Event()
        shutdown_event.set()
        mock_conn = self._setup_mock_conn(mock_cls)

        result = self._make_email_info()._idle_wait_for_notification(
            shutdown_event, threading.Event()
        )

        self.assertFalse(result)
        mock_conn.idle_check.assert_not_called()
        mock_conn.idle_done.assert_called_once()

    @patch("imapclient.IMAPClient")
    def test_returns_false_on_shutdown_during_idle_check(self, mock_cls):
        """Shutdown event set inside idle_check causes False return after idle_done."""
        shutdown_event = threading.Event()

        def idle_check_side_effect(timeout):
            shutdown_event.set()  # signal shutdown while waiting
            return []  # no new mail

        mock_conn = self._setup_mock_conn(mock_cls)
        mock_conn.idle_check.side_effect = idle_check_side_effect

        result = self._make_email_info()._idle_wait_for_notification(
            shutdown_event, threading.Event()
        )

        self.assertFalse(result)
        mock_conn.idle_done.assert_called_once()

    @patch("imapclient.IMAPClient")
    def test_leaves_idle_when_ingest_disabled_during_idle_wait(self, mock_cls):
        """Disabling email ingest mid-IDLE must leave IDLE within the 2s poll
        loop and return to the loop top (where the watcher parks), instead of
        waiting indefinitely for a mail notification."""
        store = ConfigStore({"email.enabled": True})
        email_config = EmailConfig(
            email="testuser",
            password="test_password",
            server="imap.example.com",
            mailbox="INBOX",
            imap_idle=True,
        )
        with patch("services.email_client.geturls.GetURLs"):
            email_info = EmailInfo(email_config, config_store=store)

        mock_conn = mock_cls.return_value.__enter__.return_value
        mock_conn.search.return_value = []

        def idle_check_side_effect(timeout):
            store.update("email.enabled", False)  # disable while IDLE
            if mock_conn.idle_check.call_count >= 2:
                # Unfixed code keeps looping IDLE; raise to stop the test.
                raise RuntimeError("idle_check called too many times")
            return []

        mock_conn.idle_check.side_effect = idle_check_side_effect

        result = email_info._idle_wait_for_notification(
            threading.Event(), threading.Event()
        )

        self.assertTrue(result)
        self.assertEqual(mock_conn.idle_check.call_count, 1)
        mock_conn.idle_done.assert_called_once()

    @patch("services.email_client.ff_logging.log_failure")
    @patch("imapclient.IMAPClient")
    def test_returns_true_and_logs_on_connection_error(
        self, mock_cls, mock_log_failure
    ):
        """Exception during IDLE is caught, logged, and True is returned so get_urls() runs."""
        mock_cls.return_value.__enter__.side_effect = Exception("Connection refused")

        result = self._make_email_info()._idle_wait_for_notification(
            threading.Event(), threading.Event()
        )

        self.assertTrue(result)
        mock_log_failure.assert_called_once()

    @patch("services.email_client.time.monotonic")
    @patch("imapclient.IMAPClient")
    def test_reissues_idle_after_9_minutes(self, mock_cls, mock_monotonic):
        """When 9 minutes elapse without notification, returns True so get_urls() runs as a safety fallback."""
        mock_monotonic.side_effect = [0.0, 541.0]

        mock_conn = self._setup_mock_conn(mock_cls)
        mock_conn.idle_check.return_value = []  # no mail signalled during IDLE

        result = self._make_email_info()._idle_wait_for_notification(
            threading.Event(), threading.Event()
        )

        self.assertTrue(result)
        mock_conn.idle.assert_called_once()
        mock_conn.idle_done.assert_called_once()

    @patch("services.email_client.time.monotonic")
    @patch("imapclient.IMAPClient")
    def test_idle_refresh_calls_idle_done_and_returns_true(
        self, mock_cls, mock_monotonic
    ):
        """When 9-minute refresh timeout is reached, idle_done is called and True is returned."""
        mock_monotonic.side_effect = [0.0, 545.0]

        mock_conn = self._setup_mock_conn(mock_cls)
        mock_conn.idle_check.return_value = []

        result = self._make_email_info()._idle_wait_for_notification(
            threading.Event(), threading.Event()
        )

        self.assertTrue(result)
        mock_conn.idle_done.assert_called_once()

    def test_update_from_config_store_syncs_ini_paths(self):
        """EmailInfo.update_from_config_store hot-reloads calibre.default_ini and calibre.personal_ini."""
        init_store = ConfigStore({})
        email_config = EmailConfig(email="u", password="p", server="s")
        ei = EmailInfo(email_config, init_store)
        self.assertEqual(ei.default_ini, init_store.get_resolved_default_ini())
        self.assertEqual(ei.personal_ini, "")

        with tempfile.TemporaryDirectory() as tmp_dir:
            store = ConfigStore({})
            store.update("calibre.default_ini", tmp_dir)
            store.update("calibre.personal_ini", os.path.join(tmp_dir, "personal.ini"))

            with patch.object(ei, "_build_geturls") as mock_rebuild:
                changed = ei.update_from_config_store(store)

            self.assertTrue(changed)
            self.assertEqual(ei.default_ini, os.path.join(tmp_dir, "defaults.ini"))
            self.assertEqual(ei.personal_ini, os.path.join(tmp_dir, "personal.ini"))
            mock_rebuild.assert_called_once()

    def test_email_watcher_reingests_cancelled_url(self):
        """email_watcher must allow re-ingesting a URL whose active_urls entry has status='cancelled'."""
        email_config = EmailConfig(email="u", password="p", server="s", sleep_time=1)
        store = ConfigStore({})
        ei = EmailInfo(email_config, store)
        ei.sleep_time = 0
        mock_notif = MagicMock()
        ingress_q = Queue()
        url_parsers = {
            "archiveofourown": (
                re.compile(r"(archiveofourown\.org/works/\d+)"),
                "",
            )
        }
        # Simulate a URL that was previously cancelled via cancel-retry
        active_urls: ActiveUrlsDict = {
            "archiveofourown.org/works/12345": {
                "site": "archiveofourown",
                "status": "cancelled",
            }
        }

        with (
            patch.object(
                ei,
                "get_urls",
                side_effect=[
                    {"https://archiveofourown.org/works/12345"},
                    KeyboardInterrupt,
                ],
            ),
            patch("services.email_watcher.time.sleep", side_effect=KeyboardInterrupt),
        ):
            try:
                email_watcher(
                    ei,
                    mock_notif,
                    ingress_q,
                    url_parsers,
                    active_urls,
                    False,
                    threading.Event(),
                    MagicMock(),
                    store,
                    threading.Event(),
                )
            except KeyboardInterrupt:
                pass

        queued = ingress_q.get(timeout=5.0)
        self.assertEqual(queued.url, "archiveofourown.org/works/12345")
        self.assertEqual(
            active_urls["archiveofourown.org/works/12345"]["status"], "queued"
        )


if __name__ == "__main__":
    unittest.main()
