"""
Supervisor Service for AutomatedFanfic

This module implements a process supervisor that hosts lightweight helper services
(Email Watcher, Waiter, Coordinator) as threads within a single process.
This significantly reduces memory usage by sharing the Python interpreter instance
while maintaining isolation from the main process.
"""

import threading
import signal
import time

from calibre_integration.client_interface import CalibreClient
from notifications import notification_wrapper
import ff_logging
from services import ff_waiter, coordinator, library_poller
from services.email_client import EmailInfo
from services.email_watcher import email_watcher
from models.context import SharedIPCContext


def run_supervisor(
    ipc: SharedIPCContext,
    email_info: EmailInfo,
    notification_info: notification_wrapper.NotificationWrapper,
    url_parsers: dict,
    calibre_client: CalibreClient | None = None,
) -> None:
    """Entry point for the Supervisor process.

    Hosts the Email Watcher, Fanfic Waiter, and Coordinator services as threads
    within a single process, monitoring their health and coordinating graceful
    shutdown on SIGTERM/SIGINT.

    Args:
        ipc (SharedIPCContext): Shared multiprocessing queues, active_urls map,
            history_recorder, config_store, shutdown_event, log_queue, and verbosity flag.
        email_info (EmailInfo): Configured email ingestion settings and credentials.
        notification_info (NotificationWrapper): Notification dispatcher for disabled
            site alerts.
        url_parsers (dict): Compiled URL regex parsers for site identification.
    """
    worker_queues = ipc.worker_queues
    ingress_queue = ipc.ingress_queue
    waiting_queue = ipc.waiting_queue
    active_urls = ipc.active_urls
    verbose = ipc.verbose
    history_recorder = ipc.history_recorder
    config_store = ipc.config_store
    log_queue = ipc.log_queue
    scale_queue = ipc.scale_queue
    shutdown_event = ipc.shutdown_event
    check_emails_event = (
        ipc.check_emails_event
        if ipc.check_emails_event is not None
        else threading.Event()
    )
    coordinator_status = (
        ipc.coordinator_status if ipc.coordinator_status is not None else {}
    )
    sync_poller_event = (
        ipc.sync_poller_event
        if ipc.sync_poller_event is not None
        else threading.Event()
    )
    active_polls = ipc.active_polls if ipc.active_polls is not None else {}
    poller_last_sync = ipc.poller_last_sync if ipc.poller_last_sync is not None else {}
    poller_store = ipc.poller_store

    # Initialize logging for this process
    ff_logging.init_process_logging(
        verbose,
        color="\033[92m",  # Green for Supervisor
        log_queue=log_queue,
        config_store=config_store,
        is_web_server=False,
    )

    threads = []

    # helper for signal handling
    def signal_handler(signum, frame):
        ff_logging.log_debug(
            f"Supervisor received signal {signum}, shutting down threads..."
        )
        shutdown_event.set()
        # Unblock services waiting on queue.get() calls.
        try:
            ingress_queue.put(None)
        except Exception:
            pass
        try:
            waiting_queue.put(None)
        except Exception:
            pass

    # Register signal handlers for graceful shutdown (SIGTERM from ProcessManager)
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    try:
        ff_logging.log("Supervisor: Starting helper services...")

        # 1. Email Watcher Thread (parks itself at runtime while email ingest
        # is disabled, so email.enabled is hot-reloadable)
        email_thread = threading.Thread(
            target=email_watcher,
            args=(
                email_info,
                notification_info,
                ingress_queue,
                url_parsers,
                active_urls,
                verbose,
                shutdown_event,
                history_recorder,
                config_store,
                check_emails_event,
            ),
            name="EmailWatcher",
        )
        threads.append(email_thread)

        # 2. Waiter Thread
        waiter_thread = threading.Thread(
            target=ff_waiter.wait_processor,
            args=(
                ingress_queue,
                waiting_queue,
                verbose,
                shutdown_event,
                history_recorder,
                active_urls,
            ),
            name="Waiter",
        )
        threads.append(waiter_thread)

        # 3. Coordinator Thread
        coord_thread = threading.Thread(
            target=coordinator.start_coordinator,
            args=(
                ingress_queue,
                worker_queues,
                verbose,
                shutdown_event,
                active_urls,
                history_recorder,
                url_parsers,
                config_store,
                scale_queue,
                coordinator_status,
            ),
            name="Coordinator",
        )
        threads.append(coord_thread)

        # 4. Library Poller Thread
        poller_thread = threading.Thread(
            target=library_poller.run_library_poller,
            args=(
                ingress_queue,
                active_urls,
                config_store,
                shutdown_event,
                coordinator_status,
                active_polls,
                poller_last_sync,
                sync_poller_event,
                calibre_client,
                poller_store,
                url_parsers,
                verbose,
            ),
            name="LibraryPoller",
        )
        threads.append(poller_thread)

        # Start all threads
        for t in threads:
            t.start()
            ff_logging.log_debug(f"Supervisor: Started {t.name}")

        # Keep the main thread alive until shutdown
        while not shutdown_event.is_set():
            # Check if any critical thread has died unexpectedly
            for t in threads:
                if not t.is_alive():
                    ff_logging.log_failure(
                        f"Supervisor: Critical thread {t.name} died! Shutting down supervisor to trigger restart."
                    )
                    shutdown_event.set()
                    break

            if not shutdown_event.is_set():
                time.sleep(1.0)  # Check every second

    except Exception as e:
        ff_logging.log_failure(f"Supervisor: Error in main loop: {e}")
        shutdown_event.set()
    finally:
        ff_logging.log("Supervisor: Waiting for threads to stop...")
        for t in threads:
            if t.is_alive():
                t.join(timeout=5.0)
                if t.is_alive():
                    ff_logging.log(
                        f"Supervisor: Thread {t.name} did not stop gracefully",
                        "WARNING",
                    )

        ff_logging.log("Supervisor: Shutdown complete")
