import unittest
from unittest.mock import MagicMock, patch
from services import supervisor
from models.context import SharedIPCContext


class TestSupervisor(unittest.TestCase):
    def setUp(self):
        self.worker_queues = {"worker_1": MagicMock()}
        self.ingress_queue = MagicMock()
        self.waiting_queue = MagicMock()
        self.email_info = MagicMock()
        self.notification_info = MagicMock()
        self.url_parsers = {}
        self.active_urls = {}
        self.mock_history_recorder = MagicMock()
        self.mock_config_store = MagicMock()
        self.scale_queue = MagicMock()
        self.shutdown_event = MagicMock()
        self.ipc = SharedIPCContext(
            ingress_queue=self.ingress_queue,
            waiting_queue=self.waiting_queue,
            worker_queues=self.worker_queues,
            active_urls=self.active_urls,
            history_recorder=self.mock_history_recorder,
            config_store=self.mock_config_store,
            scale_queue=self.scale_queue,
            shutdown_event=self.shutdown_event,
            verbose=False,
        )

    @patch("services.supervisor.ff_logging")
    @patch("threading.Thread")
    @patch("services.supervisor.time.sleep")
    @patch("services.supervisor.signal.signal")
    def test_run_supervisor_starts_threads(
        self, mock_signal, mock_sleep, mock_thread, mock_logging
    ):
        """Test that run_supervisor starts the expected threads."""
        self.shutdown_event.is_set.side_effect = [False, True, True, True, True]
        self.ipc.verbose = True
        self.mock_config_store.get.return_value = True

        supervisor.run_supervisor(
            self.ipc,
            self.email_info,
            self.notification_info,
            self.url_parsers,
        )

        self.assertEqual(mock_thread.call_count, 4)

        targets = [call_args[1]["target"] for call_args in mock_thread.call_args_list]
        self.assertTrue(any("email_watcher" in str(t) for t in targets))
        self.assertTrue(any("wait_processor" in str(t) for t in targets))
        self.assertTrue(any("start_coordinator" in str(t) for t in targets))
        self.assertTrue(any("run_library_poller" in str(t) for t in targets))

        for thread_mock in (mock_thread.return_value,):
            thread_mock.start.assert_called()

        mock_logging.init_process_logging.assert_called_once_with(
            True,
            color="\033[92m",
            log_queue=None,
            config_store=self.mock_config_store,
            is_web_server=False,
        )

    @patch("services.supervisor.ff_logging")
    @patch("threading.Thread")
    @patch("services.supervisor.time.sleep")
    @patch("services.supervisor.signal.signal")
    def test_run_supervisor_starts_email_watcher_even_when_email_ingest_disabled(
        self, mock_signal, mock_sleep, mock_thread, mock_logging
    ):
        """The EmailWatcher thread is always created; it parks itself at runtime
        when email.enabled is False (hot-reloadable, like the library poller)."""
        self.shutdown_event.is_set.side_effect = [False, True, True, True, True]
        self.mock_config_store.get.return_value = False

        supervisor.run_supervisor(
            self.ipc,
            self.email_info,
            self.notification_info,
            self.url_parsers,
        )

        self.assertEqual(mock_thread.call_count, 4)

        targets = [call_args[1]["target"] for call_args in mock_thread.call_args_list]
        self.assertTrue(any("email_watcher" in str(t) for t in targets))
        self.assertTrue(any("wait_processor" in str(t) for t in targets))
        self.assertTrue(any("start_coordinator" in str(t) for t in targets))
        self.assertTrue(any("run_library_poller" in str(t) for t in targets))

    @patch("services.supervisor.ff_logging")
    @patch("threading.Thread")
    @patch("services.supervisor.time.sleep")
    @patch("services.supervisor.signal.signal")
    def test_run_supervisor_enables_web_logging_when_log_queue_provided(
        self, mock_signal, mock_sleep, mock_thread, mock_logging
    ):
        """Supervisor passes log_queue and config_store into init_process_logging."""
        self.shutdown_event.is_set.side_effect = [True]
        mock_log_queue = MagicMock()
        self.ipc.log_queue = mock_log_queue

        supervisor.run_supervisor(
            self.ipc,
            self.email_info,
            self.notification_info,
            self.url_parsers,
        )

        mock_logging.init_process_logging.assert_called_once_with(
            False,
            color="\033[92m",
            log_queue=mock_log_queue,
            config_store=self.mock_config_store,
            is_web_server=False,
        )

        mock_logging.reset_mock()
        self.shutdown_event.is_set.side_effect = [True]
        mock_store = MagicMock()
        self.ipc.log_queue = None
        self.ipc.config_store = mock_store
        supervisor.run_supervisor(
            self.ipc,
            self.email_info,
            self.notification_info,
            self.url_parsers,
        )
        mock_logging.init_process_logging.assert_called_once_with(
            False,
            color="\033[92m",
            log_queue=None,
            config_store=mock_store,
            is_web_server=False,
        )

    @patch("services.supervisor.ff_logging")
    @patch("threading.Thread")
    @patch("services.supervisor.time.sleep")
    @patch("services.supervisor.signal.signal")
    def test_run_supervisor_detects_dead_thread(
        self, mock_signal, mock_sleep, mock_thread, mock_logging
    ):
        """Test that supervisor detects a dead thread and shuts down."""
        t1 = MagicMock()
        t2 = MagicMock()
        t3 = MagicMock()
        t4 = MagicMock()
        mock_thread.side_effect = [t1, t2, t3, t4]

        t1.is_alive.return_value = False
        t2.is_alive.return_value = True
        t3.is_alive.return_value = True
        t4.is_alive.return_value = True

        self.shutdown_event.is_set.return_value = False

        def set_effect():
            self.shutdown_event.is_set.return_value = True

        self.shutdown_event.set.side_effect = set_effect

        supervisor.run_supervisor(
            self.ipc,
            self.email_info,
            self.notification_info,
            self.url_parsers,
        )

        mock_logging.log_failure.assert_called()
        self.shutdown_event.set.assert_called()


if __name__ == "__main__":
    unittest.main()
