"""
Main pipeline logic for URL worker processes.

Worker-Coordinator Communication:
    Workers communicate with the coordinator through two queues:
    1. ingress_queue: For WORKER_IDLE signals and force re-queues back to coordinator
    2. waiting_queue: For failed downloads needing exponential backoff via ff_waiter

    When a worker finishes processing all tasks for a site, it sends:
    ('WORKER_IDLE', worker_id, finished_site) to the ingress_queue.

    When a download fails and needs retry, it goes to the waiting_queue
    where ff_waiter applies exponential backoff before re-submitting.
"""

from datetime import date, datetime, timedelta, timezone
from queue import Empty
import random
import threading
import time
import uuid
import traceback
from typing import cast

lazy from fanficfare.fetchers.base_fetcher import LWPCookieJar
from calibre_integration import epub_utils
from models.active_urls import (
    mark_url_processing,
    mark_url_queued,
    remove_active_url,
    update_url_progress,
    update_url_title,
)
from models import fanfic_info
from models.active_urls import ActiveUrlEntry
from models.context import WorkerContext
from models.queue_types import IngressQueue, WorkerQueue
from services import poller_scheduler
import ff_logging
import antibot
from antibot import cookies
from antibot import flaresolverr
from utils import system_utils

# Import from sibling modules
from . import common, fff_runner, handlers

# Cooldown applied between a failed task and the next queued task on the same site,
# compensating for FanFicFare's SleepDecorator being bypassed when a request raises.
FAILURE_COOLDOWN_SECONDS: float = 5.0

_worker_local = threading.local()


def _signal_worker_idle(
    ingress_queue: IngressQueue,
    worker_id: str,
    current_site: str | None,
    *,
    suppress_errors: bool = True,
) -> None:
    """Signal WORKER_IDLE to the coordinator if the worker was holding a site lock.

    Args:
        ingress_queue (IngressQueue): Unified task ingress queue read by the coordinator.
        worker_id (str): Identifier of the worker releasing its site assignment.
        current_site (str | None): Site identifier whose lock is being released, or
            None if the worker is not currently assigned to a site.
        suppress_errors (bool, optional): Whether to swallow queue errors (e.g., during
            process shutdown). Defaults to True.
    """
    if current_site is None:
        return
    if suppress_errors:
        try:
            ingress_queue.put(("WORKER_IDLE", worker_id, current_site))
        except Exception:
            pass
    else:
        ingress_queue.put(("WORKER_IDLE", worker_id, current_site))
    ff_logging.set_thread_site(None)
    ff_logging.clear_thread_task()


def _handle_poll_check(
    fanfic: fanfic_info.FanficInfo,
    ctx: WorkerContext,
) -> bool:
    """Execute a lightweight metadata-only poll probe and decide whether to download.

    Returns:
        bool: True if an update or completion was detected and the task has been
            handed off to the standard download pipeline; False otherwise.
    """
    site = fanfic.site
    try:
        poller_store = ctx.poller_store
        if poller_store is None:
            ff_logging.log(
                f"({site}) Poller probe skipped for {fanfic.url}: poller_store is not configured",
                "WARNING",
            )
            return False

        probe = fff_runner.probe_story_metadata(ctx.cdb_info, fanfic)
        now = datetime.now(timezone.utc)
        site_cfg = handlers.resolve_site_poller_config(ctx.config_store, site)
        tracked = poller_store.get_tracked_story(fanfic.url)

        if probe.story_deleted:
            error_msg = (
                probe.error
                or (str(probe.exception) if probe.exception is not None else None)
                or "Story deleted"
            )
            poller_store.record_probe_outcome(
                url=fanfic.url,
                site=site,
                outcome="deleted",
                checked_at=now,
                next_check_at=None,
                remote_chapters=probe.num_chapters,
                remote_updated_at=probe.date_updated,
                remote_status=probe.status,
                error_message=error_msg,
                advance_baseline=False,
                mark_deleted=True,
            )
            ff_logging.log(
                f"({site}) Poller probe: story deleted remotely ({fanfic.url}): {error_msg}",
                "WARNING",
            )
            return False

        if probe.has_error:
            if flaresolverr.is_flaresolverr_crash(
                probe.error
            ) or flaresolverr.is_flaresolverr_crash(probe.exception):
                flaresolverr.recover_flaresolverr_crashes(
                    target_site=site,
                    personal_ini_path=ctx.cdb_info.personal_ini,
                )
            next_consecutive_errors = (
                (tracked.consecutive_errors + 1) if tracked is not None else 1
            )
            next_check_at = poller_scheduler.compute_error_backoff(
                now,
                next_consecutive_errors,
                site_cfg.max_error_backoff_days,
            )
            error_msg = (
                probe.error
                or (str(probe.exception) if probe.exception is not None else None)
                or "Metadata probe failed"
            )
            poller_store.record_probe_outcome(
                url=fanfic.url,
                site=site,
                outcome="error",
                checked_at=now,
                next_check_at=next_check_at,
                remote_chapters=probe.num_chapters,
                remote_updated_at=probe.date_updated,
                remote_status=probe.status,
                error_message=error_msg,
                advance_baseline=False,
            )
            ff_logging.log(
                f"({site}) Poller probe error for {fanfic.url}: {error_msg} "
                f"(backing off until {next_check_at.isoformat()})",
                "WARNING",
            )
            return False

        is_completed = (
            probe.status is not None and probe.status.strip().lower() == "completed"
        )
        chapters_increased = (
            tracked is not None
            and tracked.known_chapters is not None
            and probe.num_chapters is not None
            and probe.num_chapters > tracked.known_chapters
        )
        exact_date_advanced = (
            tracked is not None
            and tracked.update_date_exact
            and tracked.last_update_date is not None
            and probe.date_updated is not None
            and probe.date_updated > tracked.last_update_date
        )

        if not (chapters_increased or exact_date_advanced or is_completed):
            effective_update_date = probe.date_updated or (
                tracked.last_update_date if tracked is not None else None
            )
            recent_downloads = poller_store.get_recent_download_timestamps(
                fanfic.url,
                now - timedelta(days=site_cfg.cool_max_age_days),
            )
            next_check_at = poller_scheduler.compute_predictive_next_check(
                now,
                effective_update_date,
                recent_downloads,
                site_cfg,
                random.Random(),
            )
            poller_store.record_probe_outcome(
                url=fanfic.url,
                site=site,
                outcome="unchanged",
                checked_at=now,
                next_check_at=next_check_at,
                remote_chapters=probe.num_chapters,
                remote_updated_at=probe.date_updated,
                remote_status=probe.status,
                error_message=None,
                advance_baseline=True,
            )
            ff_logging.log(
                f"({site}) Poller probe: no update for {fanfic.url} "
                f"(next check {next_check_at.isoformat()})"
            )
            return False

        outcome = "completed" if is_completed else "update_found"
        effective_update_date = probe.date_updated or (
            tracked.last_update_date if tracked is not None else None
        )
        recent_downloads = poller_store.get_recent_download_timestamps(
            fanfic.url,
            now - timedelta(days=site_cfg.cool_max_age_days),
        )
        handoff_next_check_at = poller_scheduler.compute_predictive_next_check(
            now,
            effective_update_date,
            recent_downloads,
            site_cfg,
            random.Random(),
        )
        poller_store.record_probe_outcome(
            url=fanfic.url,
            site=site,
            outcome=outcome,
            checked_at=now,
            next_check_at=handoff_next_check_at,
            remote_chapters=probe.num_chapters,
            remote_updated_at=probe.date_updated,
            remote_status=probe.status,
            error_message=None,
            advance_baseline=False,
        )

        fanfic.behavior = None
        fanfic.source = "poller"
        if probe.title and not fanfic.title:
            fanfic.title = probe.title
        _worker_local.probed_chapters = probe.num_chapters
        _worker_local.probed_date_updated = probe.date_updated
        _worker_local.probed_completed = is_completed

        if ctx.active_urls is not None:
            mark_url_queued(
                ctx.active_urls,
                fanfic.url,
                site=site,
                title=fanfic.title,
                calibre_id=fanfic.calibre_id,
                source="poller",
            )
        ctx.history_recorder.record_download_created(
            fanfic.url,
            site,
            behavior=None,
            source="poller",
        )
        ff_logging.log(
            f"({site}) Poller probe: {outcome} for {fanfic.url} — handing off to download pipeline"
        )
        return True
    finally:
        if ctx.active_polls is not None:
            ctx.active_polls.pop(site, None)


def _run_fff_with_progress(
    ctx: WorkerContext,
    fanfic: fanfic_info.FanficInfo,
    path_or_url: str,
    temp_dir: str,
) -> fff_runner.FanFicFareResult:
    """Run a FanFicFare download with live chapter progress in `active_urls`.

    Registers a thread-local progress sink for the duration of the download so
    FFF's per-chapter notifications surface as `progress` (an integer 0-100)
    on the shared active_urls entry. The sink is always cleared afterwards,
    even when the download raises.
    """
    url = fanfic.url

    def _on_progress(percent: float, _story_url: str) -> None:
        update_url_progress(ctx.active_urls, url, progress=int(percent * 100))

    fff_runner.register_progress_sink(_on_progress)
    try:
        return fff_runner.execute_fanficfare_direct(
            ctx.calibre_client.cdb_info, fanfic, path_or_url, temp_dir
        )
    finally:
        fff_runner.clear_progress_sink()


def _process_task(
    fanfic: fanfic_info.FanficInfo,
    ctx: WorkerContext,
) -> bool:
    """Process a single fanfiction download or update task.

    Args:
        fanfic (FanficInfo): Fanfiction task metadata (URL, site, behavior, calibre_id).
        ctx (WorkerContext): Bundled worker dependencies (calibre_client, notification_info,
            ingress_queue, waiting_queue, retry_config, history_recorder, active_urls).

    Returns:
        bool: True if the URL should be removed from `active_urls` upon completion
            (succeeded or permanently abandoned), False if it remains active (waiting
            for retry or re-queued for force update).
    """
    _worker_local.last_task_failed = False
    _worker_local.probed_chapters = None
    _worker_local.probed_date_updated = None
    _worker_local.probed_completed = False
    site = fanfic.site
    calibre_client = ctx.calibre_client
    ingress_queue = ctx.ingress_queue
    history_recorder = ctx.history_recorder
    active_urls = ctx.active_urls

    if fanfic.behavior == "poll_check":
        should_download = _handle_poll_check(fanfic, ctx)
        if not should_download:
            return True
        if active_urls is not None:
            mark_url_processing(active_urls, fanfic.url, site=site)
        history_recorder.record_download_processing(fanfic.url, site=site)

    # Create temporary directory for processing
    with system_utils.temporary_directory() as temp_dir:
        ff_logging.log_debug(f"({site}) Using temp directory: '{temp_dir}'")
        ff_logging.log(f"({site}) Processing {fanfic.url}")

        # 1. Determine target path or URL
        path_or_url = common.get_path_or_url(fanfic, calibre_client, location=temp_dir)

        # Extract title from epub filename if we're updating an existing story
        if path_or_url.endswith(".epub"):
            extracted_title = epub_utils.extract_title_from_epub_path(path_or_url)
            if extracted_title != path_or_url:  # Only update if extraction succeeded
                fanfic.title = extracted_title
                ff_logging.set_thread_story_title(fanfic.title)
                ff_logging.log_debug(
                    f"\t({site}) Extracted title from filename: {fanfic.title}"
                )
                # Push title to active_urls so the web UI can show it immediately.
                # Merge into the existing entry to preserve heap_gen and other fields.
                update_url_title(
                    active_urls,
                    fanfic.url,
                    title=fanfic.title,
                    site=fanfic.site,
                )
                # Update the pending history DB row with the title
                history_recorder.record_download_title_update(
                    url=fanfic.url, title=fanfic.title, site=fanfic.site
                )

            # Log epub metadata for debugging
            if ff_logging.is_verbose():
                epub_utils.log_epub_metadata(path_or_url, site)

        is_new_story = path_or_url in (fanfic.url, fanfic.download_url)

        # 2. update_only mode: drop emailed URLs for stories not already in Calibre
        if is_new_story and fanfic.from_email and calibre_client.cdb_info.update_only:
            skip_message = (
                "Story not found in Calibre library and update_only is enabled"
            )
            ff_logging.log(f"\t({site}) Skipping {fanfic.url}: {skip_message}")
            history_recorder.record_download_abandoned(
                url=fanfic.url, error_message=skip_message, site=site
            )
            return True

        # 3. Handle special case: force requested but update_no_force configured
        action = "Downloading" if is_new_story else "Updating"
        ff_logging.log(f"\t({site}) {action} {path_or_url}")
        if (
            fanfic.behavior == "force"
            and calibre_client.cdb_info.update_method == "update_no_force"
        ):
            ff_logging.log_failure(
                f"({site}) Force update requested but update method is 'update_no_force'"
            )
            handlers.handle_failure(
                fanfic,
                ctx,
                error_message="Force update requested but update method is 'update_no_force'",
            )
            _worker_local.last_task_failed = True
            return handlers.check_active_removal(fanfic)

        # 4. Execute FanFicFare via direct Python API (with live progress reporting)
        fff_result = _run_fff_with_progress(ctx, fanfic, path_or_url, temp_dir)

        # Silent no-op when a poller-triggered download finds equal chapters
        if fanfic.source == "poller" and handlers.is_poller_equal_chapters_noop(
            fanfic, fff_result
        ):
            probed_date_updated: date | None = getattr(
                _worker_local, "probed_date_updated", None
            )
            probed_completed: bool = bool(
                getattr(_worker_local, "probed_completed", False)
            )
            _worker_local.probed_chapters = None
            _worker_local.probed_date_updated = None
            _worker_local.probed_completed = False
            return handlers.handle_poller_equal_chapters(
                fanfic,
                ctx,
                fff_result,
                remote_updated_at=probed_date_updated,
                mark_completed=probed_completed,
            )

        # Reactive Anubis check: if download failed, probe whether site serves an Anubis challenge
        if fff_result.has_failure and fff_result.target_url:
            cached_jar = cookies.get_site_cookiejar(site)
            solved, updated_jar = antibot.probe_and_solve_anubis(
                url=fff_result.target_url,
                user_agent=fff_result.effective_user_agent,
                cookiejar=cast(LWPCookieJar | None, cached_jar),
            )
            if solved:
                ff_logging.log(
                    f"({site}) Anubis challenge solved on reactive probe. Retrying FanFicFare..."
                )
                antibot.mark_site_anubis_protected(site)
                cookies.set_site_cookiejar(site, updated_jar)
                fff_result = _run_fff_with_progress(ctx, fanfic, path_or_url, temp_dir)
                if not fff_result.has_failure:
                    ff_logging.log(
                        f"({site}) FanFicFare retry succeeded after Anubis resolution."
                    )

        # Reactive FlareSolverr crash check: if download failed due to FlareSolverr tab crash, destroy dead session and retry
        if fff_result.has_failure:
            err_candidate = (
                str(fff_result.exception)
                if fff_result.exception is not None
                else "; ".join(fff_result.failure_messages)
            )
            if flaresolverr.is_flaresolverr_crash(err_candidate):
                ff_logging.log(
                    f"({site}) Detected FlareSolverr tab crash during download. Attempting auto-recovery..."
                )
                recovered = flaresolverr.recover_flaresolverr_crashes(
                    target_site=site,
                    personal_ini_path=calibre_client.cdb_info.personal_ini,
                )
                if recovered > 0:
                    ff_logging.log(
                        f"({site}) FlareSolverr session recovered. Retrying FanFicFare download..."
                    )
                    fff_result = _run_fff_with_progress(
                        ctx, fanfic, path_or_url, temp_dir
                    )
                    if not fff_result.has_failure:
                        ff_logging.log(
                            f"({site}) FanFicFare download succeeded after FlareSolverr session recovery."
                        )

        # 5. Evaluate result
        if fff_result.has_failure:
            if fff_result.traceback:
                error_msg = f"{fff_result.exception}\n{fff_result.traceback}".strip()
            elif fff_result.exception is not None:
                error_msg = str(fff_result.exception)
            else:
                error_msg = (
                    "; ".join(fff_result.failure_messages)
                    or "FanFicFare reported a permanent failure condition."
                )
            summary_err = (
                str(fff_result.exception)
                if fff_result.exception is not None
                else error_msg
            )
            ff_logging.log_failure(
                f"\t({site}) Failed to update {path_or_url}: {summary_err}"
            )
            handlers.handle_failure(
                fanfic,
                ctx,
                error_message=error_msg,
            )
            _worker_local.last_task_failed = True
            return handlers.check_active_removal(fanfic)

        if fff_result.is_forceable:
            # Conditions that can be resolved by force-retrying
            fanfic.behavior = "force"
            mark_url_queued(
                active_urls,
                fanfic.url,
                behavior="force",
                merge=True,
            )
            ingress_queue.put(fanfic)
            return False  # Keep in active_urls; re-queued for force retry

        # 6. Integrate with Calibre (Process Addition)
        update_url_progress(
            active_urls,
            fanfic.url,
            progress_detail="Adding to Calibre…",
        )
        probed_chapters: int | None = getattr(_worker_local, "probed_chapters", None)
        probed_completed = bool(getattr(_worker_local, "probed_completed", False))
        _worker_local.probed_chapters = None
        _worker_local.probed_date_updated = None
        _worker_local.probed_completed = False
        if probed_chapters is not None or probed_completed:
            result = handlers.process_fanfic_addition(
                fanfic,
                ctx,
                temp_dir,
                path_or_url,
                known_chapters=probed_chapters,
                mark_completed=probed_completed,
            )
        else:
            result = handlers.process_fanfic_addition(
                fanfic,
                ctx,
                temp_dir,
                path_or_url,
            )
        if getattr(fanfic, "retry_decision", None) is not None:
            _worker_local.last_task_failed = True

        return result


def url_worker(
    queue: WorkerQueue,
    ctx: WorkerContext,
    worker_id: str,
    verbose: bool = False,
    idle_timeout: float = 0.0,
) -> None:
    """Main worker loop for processing fanfiction downloads on a dedicated thread.

    Consumes `FanficInfo` tasks from `queue`, processes each via `_process_task`,
    updates `ctx.active_urls` and `ctx.history_recorder`, and signals `WORKER_IDLE`
    to `ctx.ingress_queue` when the worker's queue drains or on shutdown.

    Args:
        queue (WorkerQueue): Worker-specific task queue populated by the Coordinator.
        ctx (WorkerContext): Bundled worker dependencies and shared IPC state.
        worker_id (str): Unique identifier for this worker (e.g., 'worker_0').
        verbose (bool, optional): Enable verbose debug logging. Defaults to False.
        idle_timeout (float | None, optional): Maximum idle duration in seconds
            before terminating the worker thread. If None, the worker runs permanently.
            Defaults to None.
    """
    # Initialize logging for this process
    ff_logging.set_verbose(verbose)

    # Set unique color used for all logs in this thread
    try:
        # Extract ID number from "worker_12" -> 12
        w_index = int(worker_id.split("_")[-1])
    except ValueError, IndexError:
        w_index = 0

    worker_color = ff_logging.get_color_for_worker(w_index)
    ff_logging.set_thread_color(worker_color)

    ff_logging.log(f"Worker {worker_id} started")

    ingress_queue = ctx.ingress_queue
    active_urls = ctx.active_urls

    # Track current site being processed and whether its previous task failed
    current_site: str | None = None
    last_task_failed = False
    last_active_time = time.monotonic()

    while True:
        try:
            # Blocking get: short timeout when assigned a site to detect queue drain quickly,
            # longer timeout when already idle to avoid 100ms IPC polling against SyncManager.
            try:
                poll_timeout = 0.05 if current_site is not None else 2.0
                fanfic = queue.get(timeout=poll_timeout)

                # Check for Poison Pill (None)
                if fanfic is None:
                    _signal_worker_idle(ingress_queue, worker_id, current_site)
                    current_site = None
                    last_task_failed = False
                    ff_logging.log(f"Worker {worker_id} stopping", "HEADER")
                    break

            except Empty:
                # Queue is empty - signal idle if we were processing a site
                if current_site is not None:
                    finished_site = current_site
                    _signal_worker_idle(
                        ingress_queue,
                        worker_id,
                        finished_site,
                        suppress_errors=False,
                    )
                    ff_logging.log_debug(
                        f"Worker {worker_id} signaling idle after draining {finished_site} queue"
                    )
                    current_site = None
                    last_task_failed = False
                    system_utils.reclaim_memory()
                    last_active_time = time.monotonic()
                    continue

                if idle_timeout > 0.0 and (
                    time.monotonic() - last_active_time >= idle_timeout
                ):
                    ff_logging.log_debug(
                        f"Worker {worker_id} reached idle timeout ({idle_timeout}s) - stopping thread"
                    )
                    try:
                        ingress_queue.put(("WORKER_STOPPED", worker_id, None))
                    except Exception as e:
                        ff_logging.log_debug(
                            f"Worker {worker_id} failed to signal stop to ingress queue: {e}"
                        )
                    system_utils.reclaim_memory()
                    break

                # Continue waiting for more work
                continue

            except Exception as e:
                if isinstance(e, ValueError):  # Queue closed
                    _signal_worker_idle(ingress_queue, worker_id, current_site)
                    current_site = None
                    last_task_failed = False
                    ff_logging.log(f"Worker {worker_id} queue closed", "WARNING")
                    break
                ff_logging.log_failure(f"Worker {worker_id} error waiting: {e}")
                time.sleep(1)
                continue

            # If the previous task on this site failed, FanFicFare's post-request
            # SleepDecorator was bypassed; cool down before hitting the site again.
            if last_task_failed and current_site == fanfic.site:
                ff_logging.log_debug(
                    f"({fanfic.site}) Cooling down {FAILURE_COOLDOWN_SECONDS}s after previous failure before next task"
                )
                time.sleep(FAILURE_COOLDOWN_SECONDS)

            is_poll_check = fanfic.behavior == "poll_check"

            # If the task was cancelled while queued, drop it immediately
            if not is_poll_check and active_urls is not None:
                try:
                    meta = dict(active_urls.get(fanfic.url, {}))
                    if meta.get("status") == "cancelled":
                        remove_active_url(active_urls, fanfic.url)
                        ff_logging.log(
                            f"Worker {worker_id}: Dropped cancelled task {fanfic.url}"
                        )
                        continue
                except Exception:
                    pass

            # Track which site we're processing
            current_site = fanfic.site
            task_id = getattr(fanfic, "task_id", None)
            if not task_id or not isinstance(task_id, str):
                task_id = f"task-{uuid.uuid4().hex[:10]}"
            repeats = getattr(fanfic, "repeats", 0)
            if not isinstance(repeats, int):
                repeats = 0
            attempt_id = f"{task_id}-att-{repeats + 1}"
            story_title = getattr(fanfic, "title", None)
            if not isinstance(story_title, str):
                story_title = None
            ff_logging.set_thread_task(
                site=fanfic.site,
                story_url=fanfic.url,
                story_title=story_title,
                worker_id=worker_id,
                attempt_id=attempt_id,
                task_id=task_id,
            )

            # Mark as actively being processed by this worker thread
            if not is_poll_check:
                if active_urls is not None:
                    mark_url_processing(active_urls, fanfic.url, site=fanfic.site)
                ctx.history_recorder.record_download_processing(
                    fanfic.url, site=fanfic.site
                )

            # Process Task
            should_remove = True
            _worker_local.last_task_failed = False
            try:
                should_remove = _process_task(fanfic, ctx)
                last_task_failed = bool(
                    getattr(_worker_local, "last_task_failed", False)
                )
            except Exception as e:
                last_task_failed = True
                tb = traceback.format_exc()
                ff_logging.log_failure(
                    f"Worker {worker_id} crashed on task {fanfic.url}: {e}\n{tb}"
                )
                if fanfic.behavior == "poll_check":
                    should_remove = True
                else:
                    # Ensure we retry even on deep crashes
                    handlers.handle_failure(
                        fanfic,
                        ctx,
                        error_message=f"{e}\n{tb}".strip(),
                    )
                    should_remove = handlers.check_active_removal(fanfic)
            finally:
                # Update active_urls (skip for un-handed-off poll_check probes so we
                # never delete a concurrent download's active_urls entry)
                if fanfic.behavior != "poll_check" and active_urls is not None:
                    try:
                        if should_remove:
                            if fanfic.url in active_urls:
                                del active_urls[fanfic.url]
                        elif getattr(fanfic, "retry_decision", None) is not None:
                            existing = dict(active_urls.get(fanfic.url, {}))
                            if existing.get("status") != "cancelled":
                                existing.setdefault("site", fanfic.site)
                                if getattr(fanfic, "title", None):
                                    existing["title"] = fanfic.title
                                if getattr(fanfic, "calibre_id", None):
                                    existing["calibre_id"] = fanfic.calibre_id
                                existing["status"] = "waiting"
                                existing.pop("progress", None)
                                existing.pop("progress_detail", None)
                                active_urls[fanfic.url] = cast(ActiveUrlEntry, existing)
                    except Exception as e:
                        ff_logging.log_failure(
                            f"Worker {worker_id} failed to update active_urls: {e}"
                        )
                ff_logging.clear_thread_task()
                last_active_time = time.monotonic()

        except KeyboardInterrupt:
            ff_logging.log(f"Worker {worker_id} interrupted", "WARNING")
            break
        except Exception as e:
            ff_logging.log_failure(f"Worker {worker_id} critical error: {e}")
            time.sleep(5)
