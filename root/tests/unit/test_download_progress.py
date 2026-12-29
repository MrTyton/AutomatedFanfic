"""Unit tests for live download progress reporting (GitHub issue #207).

Covers:
- ``models.active_urls.update_url_progress`` merge/clamp semantics and the
  clearing of stale progress on queued/waiting/failed transitions.
- ``workers.fff_runner`` thread-local progress sink plus the idempotent,
  signature-checked ``BaseSiteAdapter.getStory`` interception.
- ``workers.pipeline`` sink registration around ``execute_fanficfare_direct``.
"""

from collections.abc import Callable
import io
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

from calibre_integration import calibredb_utils
import config
from fanficfare import adapters as fff_adapters
from fanficfare import configurable as fff_configurable
from fanficfare import writers as fff_writers
from fanficfare.adapters.base_adapter import BaseSiteAdapter
from models import active_urls
from models.active_urls import ActiveUrlEntry
from models.context import WorkerContext
from models.fanfic_info import FanficInfo
from notifications import notification_wrapper
from workers import fff_runner
from workers import pipeline
from workers.fff_runner import FanFicFareResult


class TestUpdateUrlProgress(unittest.TestCase):
    """update_url_progress merges progress fields via the read-copy-reassign pattern."""

    URL = "https://example.com/1"

    def setUp(self):
        self.store: dict[str, ActiveUrlEntry] = {
            self.URL: {
                "status": "processing",
                "site": "ao3",
                "title": "Story 1",
            }
        }

    def test_merges_progress_into_existing_entry(self):
        active_urls.update_url_progress(self.store, self.URL, progress=45)
        entry = dict(self.store[self.URL])
        self.assertEqual(
            entry,
            {"status": "processing", "site": "ao3", "title": "Story 1", "progress": 45},
        )

    def test_detail_update_preserves_progress(self):
        active_urls.update_url_progress(self.store, self.URL, progress=45)
        active_urls.update_url_progress(
            self.store, self.URL, progress_detail="Adding to Calibre…"
        )
        entry = dict(self.store[self.URL])
        self.assertEqual(entry.get("progress"), 45)
        self.assertEqual(entry.get("progress_detail"), "Adding to Calibre…")

    def test_clamps_out_of_range_percent(self):
        active_urls.update_url_progress(self.store, self.URL, progress=150)
        self.assertEqual(self.store[self.URL].get("progress"), 100)
        active_urls.update_url_progress(self.store, self.URL, progress=-5)
        self.assertEqual(self.store[self.URL].get("progress"), 0)

    def test_none_arguments_leave_fields_untouched(self):
        active_urls.update_url_progress(self.store, self.URL)
        entry = dict(self.store[self.URL])
        self.assertNotIn("progress", entry)
        self.assertNotIn("progress_detail", entry)

    def test_missing_url_gets_minimal_entry(self):
        active_urls.update_url_progress(
            self.store, "https://example.com/2", progress=10
        )
        self.assertEqual(dict(self.store["https://example.com/2"]), {"progress": 10})


class TestProgressTransitionClearing(unittest.TestCase):
    """Stale progress must never survive a status transition."""

    URL = "https://example.com/1"

    def setUp(self):
        self.store: dict[str, ActiveUrlEntry] = {
            self.URL: {"status": "processing", "site": "ao3"}
        }
        active_urls.update_url_progress(
            self.store, self.URL, progress=80, progress_detail="Downloading…"
        )

    def test_mark_url_processing_clears_progress(self):
        active_urls.mark_url_processing(self.store, self.URL, site="ao3")
        entry = dict(self.store[self.URL])
        self.assertNotIn("progress", entry)
        self.assertNotIn("progress_detail", entry)
        self.assertEqual(entry.get("status"), "processing")

    def test_mark_url_queued_merge_clears_progress(self):
        active_urls.mark_url_queued(self.store, self.URL, merge=True)
        entry = dict(self.store[self.URL])
        self.assertNotIn("progress", entry)
        self.assertNotIn("progress_detail", entry)
        self.assertEqual(entry.get("status"), "queued")

    def test_mark_url_waiting_clears_progress(self):
        ok = active_urls.mark_url_waiting(self.store, self.URL)
        self.assertTrue(ok)
        entry = dict(self.store[self.URL])
        self.assertNotIn("progress", entry)
        self.assertNotIn("progress_detail", entry)
        self.assertEqual(entry.get("status"), "waiting")

    def test_mark_url_failed_clears_progress(self):
        active_urls.mark_url_failed(self.store, self.URL, error_message="boom")
        entry = dict(self.store[self.URL])
        self.assertNotIn("progress", entry)
        self.assertNotIn("progress_detail", entry)
        self.assertEqual(entry.get("status"), "failed")


class TestProgressSink(unittest.TestCase):
    """fff_runner thread-local sink and BaseSiteAdapter.getStory interception."""

    def setUp(self):
        fff_runner.clear_progress_sink()

    def tearDown(self):
        fff_runner.clear_progress_sink()

    def test_registered_sink_is_current_for_this_thread(self):
        def sink(percent: float, url: str) -> None:
            pass

        fff_runner.register_progress_sink(sink)
        self.assertIs(fff_runner._current_progress_sink(), sink)
        fff_runner.clear_progress_sink()
        self.assertIsNone(fff_runner._current_progress_sink())

    def test_sink_is_thread_local(self):
        def main_sink(percent: float, url: str) -> None:
            pass

        fff_runner.register_progress_sink(main_sink)
        observed: list[object] = []

        def thread_body() -> None:
            observed.append(fff_runner._current_progress_sink())

            def thread_sink(percent: float, url: str) -> None:
                pass

            fff_runner.register_progress_sink(thread_sink)
            observed.append(fff_runner._current_progress_sink())
            fff_runner.clear_progress_sink()
            observed.append(fff_runner._current_progress_sink())

        thread = threading.Thread(target=thread_body)
        thread.start()
        thread.join(timeout=5)
        self.assertIsNone(observed[0])
        self.assertIsNotNone(observed[1])
        self.assertIsNot(observed[1], main_sink)
        self.assertIsNone(observed[2])
        # The main thread's sink is unaffected by the child thread's activity.
        self.assertIs(fff_runner._current_progress_sink(), main_sink)

    def test_patch_installed_idempotently(self):
        def sink(percent: float, url: str) -> None:
            pass

        fff_runner.register_progress_sink(sink)
        fff_runner.register_progress_sink(sink)  # must not double-wrap
        patched = BaseSiteAdapter.getStory
        self.assertIs(getattr(patched, fff_runner._PROGRESS_PATCH_MARKER, False), True)
        # functools.wraps preserves the original as __wrapped__; the chain must
        # terminate at the real FanFicFare function after at most one wrap.
        fn: object = patched
        hops = 0
        while getattr(fn, "__wrapped__", None) is not None:
            fn = getattr(fn, "__wrapped__")
            hops += 1
            self.assertLessEqual(hops, 2, "getStory was wrapped more than once")
        self.assertEqual(
            getattr(fn, "__module__", ""), "fanficfare.adapters.base_adapter"
        )

    def test_patch_skips_when_signature_unexpected(self):
        class LegacyAdapter:
            def getStory(self, unexpected_param=lambda x: x):
                pass

        fake_module = types.SimpleNamespace(BaseSiteAdapter=LegacyAdapter)
        saved_attempted = fff_runner._get_story_patch_attempted
        fff_runner._get_story_patch_attempted = False
        try:
            with patch.object(fff_runner, "fff_base_adapter", fake_module):
                fff_runner._ensure_get_story_patched()
            self.assertTrue(fff_runner._get_story_patch_attempted)
            self.assertIs(
                getattr(
                    LegacyAdapter.getStory, fff_runner._PROGRESS_PATCH_MARKER, False
                ),
                False,
            )
        finally:
            fff_runner._get_story_patch_attempted = saved_attempted

    def test_patch_skips_when_adapter_missing(self):
        fake_module = types.SimpleNamespace()
        saved_attempted = fff_runner._get_story_patch_attempted
        fff_runner._get_story_patch_attempted = False
        try:
            with patch.object(fff_runner, "fff_base_adapter", fake_module):
                fff_runner._ensure_get_story_patched()
            self.assertTrue(fff_runner._get_story_patch_attempted)
        finally:
            fff_runner._get_story_patch_attempted = saved_attempted

    def test_wrapper_routes_notifications_to_sink(self):
        received: list[Callable[..., object]] = []

        def fake_original(adapter: object, notification=lambda x, y: x):
            received.append(notification)
            return "story-result"

        calls: list[tuple[float, str]] = []

        def sink(percent: float, url: str) -> None:
            calls.append((percent, url))

        wrapper = fff_runner._make_get_story_wrapper(fake_original)
        fff_runner.register_progress_sink(sink)
        try:
            result = wrapper(object())
            self.assertEqual(result, "story-result")
            self.assertEqual(len(received), 1)
            received[0](0.5, "https://example.com/1")
            self.assertEqual(calls, [(0.5, "https://example.com/1")])
        finally:
            fff_runner.clear_progress_sink()

    def test_wrapper_chains_caller_notification_with_sink(self):
        received: list[Callable[..., object]] = []

        def fake_original(adapter: object, notification=lambda x, y: x):
            received.append(notification)
            return "story-result"

        caller_calls: list[tuple[float, str]] = []

        def caller_notification(percent: float, url: str) -> None:
            caller_calls.append((percent, url))

        sink_calls: list[tuple[float, str]] = []

        def sink(percent: float, url: str) -> None:
            sink_calls.append((percent, url))

        wrapper = fff_runner._make_get_story_wrapper(fake_original)
        fff_runner.register_progress_sink(sink)
        try:
            wrapper(object(), notification=caller_notification)
            received[0](0.25, "https://example.com/1")
            self.assertEqual(caller_calls, [(0.25, "https://example.com/1")])
            self.assertEqual(sink_calls, [(0.25, "https://example.com/1")])
        finally:
            fff_runner.clear_progress_sink()

    def test_wrapper_passthrough_without_sink(self):
        received: list[Callable[..., object]] = []

        def fake_original(adapter: object, notification=lambda x, y: x):
            received.append(notification)
            return "story-result"

        user_calls: list[tuple[float, str]] = []

        def user_notification(percent: float, url: str) -> None:
            user_calls.append((percent, url))

        wrapper = fff_runner._make_get_story_wrapper(fake_original)
        fff_runner.clear_progress_sink()
        result = wrapper(object(), notification=user_notification)
        self.assertEqual(result, "story-result")
        # No sink registered: the caller's notification must pass through untouched.
        self.assertIs(received[0], user_notification)
        received[0](0.75, "https://example.com/1")
        self.assertEqual(user_calls, [(0.75, "https://example.com/1")])

    def test_wrapper_swallows_sink_exceptions(self):
        received: list[Callable[..., object]] = []

        def fake_original(adapter: object, notification=lambda x, y: x):
            received.append(notification)
            return "story-result"

        def bad_sink(percent: float, url: str) -> None:
            raise RuntimeError("sink exploded")

        wrapper = fff_runner._make_get_story_wrapper(fake_original)
        fff_runner.register_progress_sink(bad_sink)
        try:
            result = wrapper(object())
            received[0](0.5, "https://example.com/1")  # must not raise
            self.assertEqual(result, "story-result")
        finally:
            fff_runner.clear_progress_sink()

    def test_wrapper_chains_positional_caller_notification_with_sink(self):
        received: list[Callable[..., object]] = []

        def fake_original(adapter: object, notification=lambda x, y: x):
            received.append(notification)
            return "story-result"

        caller_calls: list[tuple[float, str]] = []

        def caller_notification(percent: float, url: str) -> None:
            caller_calls.append((percent, url))

        sink_calls: list[tuple[float, str]] = []

        def sink(percent: float, url: str) -> None:
            sink_calls.append((percent, url))

        wrapper = fff_runner._make_get_story_wrapper(fake_original)
        fff_runner.register_progress_sink(sink)
        try:
            result = wrapper(object(), caller_notification)
            self.assertEqual(result, "story-result")
            received[0](0.25, "https://example.com/1")
            self.assertEqual(caller_calls, [(0.25, "https://example.com/1")])
            self.assertEqual(sink_calls, [(0.25, "https://example.com/1")])
        finally:
            fff_runner.clear_progress_sink()

    def test_wrapper_passthrough_on_extra_positional_args(self):
        captured: list[tuple[tuple[object, ...], dict[str, object]]] = []

        def fake_original(adapter: object, *args: object, **kwargs: object):
            captured.append((args, kwargs))
            return "story-result"

        def caller_notification(percent: float, url: str) -> None:
            pass

        sink_calls: list[tuple[float, str]] = []

        def sink(percent: float, url: str) -> None:
            sink_calls.append((percent, url))

        wrapper = fff_runner._make_get_story_wrapper(fake_original)
        fff_runner.register_progress_sink(sink)
        try:
            result = wrapper(object(), caller_notification, "extra")
            self.assertEqual(result, "story-result")
            self.assertEqual(captured, [((caller_notification, "extra"), {})])
            self.assertEqual(sink_calls, [])
        finally:
            fff_runner.clear_progress_sink()

    def test_real_fff_writer_reports_progress_via_positional_get_story(self):
        calls: list[tuple[float, str]] = []

        def sink(percent: float, url: str) -> None:
            calls.append((percent, url))

        conf = fff_configurable.Configuration(["test1.com"], "epub")
        adapter = fff_adapters.getAdapter(conf, "http://test1.com?sid=1")
        writer = fff_writers.getWriter("epub", conf, adapter)

        fff_runner.register_progress_sink(sink)
        try:
            writer.writeStory(outstream=io.BytesIO())
        finally:
            fff_runner.clear_progress_sink()

        self.assertGreaterEqual(len(calls), 2)
        percentages = [p for p, _ in calls]
        self.assertEqual(percentages, sorted(percentages))
        self.assertGreaterEqual(percentages[-1], 0.99)
        self.assertTrue(all(u == "http://test1.com?sid=1" for _, u in calls))


class TestPipelineProgressWiring(unittest.TestCase):
    """pipeline registers/clears the progress sink around every FFF download."""

    def setUp(self):
        self.fanfic = FanficInfo(
            url="http://example.com/story", site="site", title="Test Story"
        )
        self.mock_client = MagicMock(spec=calibredb_utils.CalibreDBClient)
        self.mock_client.cdb_info = MagicMock()
        self.mock_notification = MagicMock(
            spec=notification_wrapper.NotificationWrapper
        )
        self.ctx = WorkerContext(
            calibre_client=self.mock_client,
            notification_info=self.mock_notification,
            ingress_queue=MagicMock(),
            waiting_queue=MagicMock(),
            retry_config=config.RetryConfig(),
            history_recorder=MagicMock(),
            active_urls={},
        )

    @patch("workers.pipeline.fff_runner")
    @patch("workers.pipeline.handlers")
    @patch("workers.pipeline.common")
    @patch("workers.pipeline.system_utils")
    @patch("workers.pipeline.ff_logging")
    def test_process_task_registers_sink_around_download(
        self, mock_logging, mock_sys, mock_common, mock_handlers, mock_fff
    ):
        mock_sys.temporary_directory.return_value.__enter__.return_value = "/tmp"
        mock_common.get_path_or_url.return_value = "http://example.com/story"
        mock_fff.FanFicFareResult = FanFicFareResult
        mock_fff.execute_fanficfare_direct.return_value = FanFicFareResult()
        mock_handlers.process_fanfic_addition.return_value = True

        result = pipeline._process_task(self.fanfic, self.ctx)

        self.assertTrue(result)
        mock_fff.register_progress_sink.assert_called_once()
        mock_fff.execute_fanficfare_direct.assert_called_once()
        mock_fff.clear_progress_sink.assert_called_once()
        names = [call[0] for call in mock_fff.method_calls]
        self.assertLess(
            names.index("register_progress_sink"),
            names.index("execute_fanficfare_direct"),
        )
        self.assertLess(
            names.index("execute_fanficfare_direct"),
            names.index("clear_progress_sink"),
        )

    @patch("workers.pipeline.fff_runner")
    @patch("workers.pipeline.handlers")
    @patch("workers.pipeline.common")
    @patch("workers.pipeline.system_utils")
    @patch("workers.pipeline.ff_logging")
    def test_sink_callback_writes_progress_into_active_urls(
        self, mock_logging, mock_sys, mock_common, mock_handlers, mock_fff
    ):
        mock_sys.temporary_directory.return_value.__enter__.return_value = "/tmp"
        mock_common.get_path_or_url.return_value = "http://example.com/story"
        mock_fff.FanFicFareResult = FanFicFareResult
        mock_fff.execute_fanficfare_direct.return_value = FanFicFareResult()
        mock_handlers.process_fanfic_addition.return_value = True

        pipeline._process_task(self.fanfic, self.ctx)

        sink = mock_fff.register_progress_sink.call_args[0][0]
        self.ctx.active_urls[self.fanfic.url] = {
            "status": "processing",
            "site": "site",
        }
        sink(0.456, self.fanfic.url)
        entry = dict(self.ctx.active_urls[self.fanfic.url])
        self.assertEqual(entry.get("progress"), 45)

    @patch("workers.pipeline.fff_runner")
    @patch("workers.pipeline.handlers")
    @patch("workers.pipeline.common")
    @patch("workers.pipeline.system_utils")
    @patch("workers.pipeline.ff_logging")
    def test_calibre_phase_sets_progress_detail(
        self, mock_logging, mock_sys, mock_common, mock_handlers, mock_fff
    ):
        mock_sys.temporary_directory.return_value.__enter__.return_value = "/tmp"
        mock_common.get_path_or_url.return_value = "http://example.com/story"
        mock_fff.FanFicFareResult = FanFicFareResult
        mock_fff.execute_fanficfare_direct.return_value = FanFicFareResult()
        mock_handlers.process_fanfic_addition.return_value = True

        pipeline._process_task(self.fanfic, self.ctx)

        entry = dict(self.ctx.active_urls.get(self.fanfic.url, {}))
        self.assertEqual(entry.get("progress_detail"), "Adding to Calibre…")

    @patch("workers.pipeline.fff_runner")
    def test_run_fff_with_progress_returns_result(self, mock_fff):
        expected = FanFicFareResult()
        mock_fff.execute_fanficfare_direct.return_value = expected
        result = pipeline._run_fff_with_progress(
            self.ctx, self.fanfic, "http://example.com/story", "/tmp"
        )
        self.assertIs(result, expected)

    @patch("workers.pipeline.fff_runner")
    def test_run_fff_with_progress_clears_sink_on_exception(self, mock_fff):
        mock_fff.execute_fanficfare_direct.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            pipeline._run_fff_with_progress(
                self.ctx, self.fanfic, "http://example.com/story", "/tmp"
            )
        mock_fff.register_progress_sink.assert_called_once()
        mock_fff.clear_progress_sink.assert_called_once()
