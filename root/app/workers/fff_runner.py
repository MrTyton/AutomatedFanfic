"""
FanFicFare execution engine and configuration bridge.
"""

import configparser
import copy
from dataclasses import dataclass, field
from datetime import date, datetime
import functools
import importlib.metadata
import inspect
import optparse
from pathlib import Path
import re
import threading
import traceback
from collections.abc import Callable
from typing import cast

lazy from fanficfare import adapters as fff_adapters
lazy from fanficfare.adapters import base_adapter as fff_base_adapter
lazy from fanficfare import cli as fff_cli
lazy from fanficfare import exceptions as fff_exceptions
lazy from fanficfare.fetchers.base_fetcher import LWPCookieJar
from calibre_integration import calibre_info
from config.ini_resolver import read_ini_file_cached
from models import fanfic_info
from parsers import regex_parsing
import antibot
import ff_logging
from utils import thread_stdout
from utils import url_utils
from antibot import cookies
from antibot import impersonation

# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------


@dataclass
class FanFicFareResult:
    """Structured result from a FanFicFare direct API call."""

    failure_messages: list[str] = field(default_factory=list)
    forceable_messages: list[str] = field(default_factory=list)
    exception: BaseException | None = None
    traceback: str = ""
    target_url: str = ""
    effective_user_agent: str = ""
    captured_output: str = ""

    @property
    def has_failure(self) -> bool:
        return bool(self.failure_messages) or self.exception is not None

    @property
    def is_forceable(self) -> bool:
        return bool(self.forceable_messages)


@dataclass
class MetadataProbeResult:
    """Structured result from a metadata-only FanFicFare story probe."""

    num_chapters: int | None = None
    date_updated: date | None = None
    status: str | None = None
    title: str | None = None
    story_deleted: bool = False
    error: str | None = None
    exception: BaseException | None = None

    @property
    def has_error(self) -> bool:
        return (
            self.story_deleted or self.error is not None or self.exception is not None
        )


_PROBE_DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%b %d, %Y",
    "%B %d, %Y",
)


def _parse_probe_chapters(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if cleaned and cleaned.isdigit():
            return int(cleaned)
    return None


def _parse_probe_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            return datetime.fromisoformat(cleaned).date()
        except ValueError:
            pass
        for fmt in _PROBE_DATE_FORMATS:
            try:
                return datetime.strptime(cleaned, fmt).date()
            except ValueError:
                continue
    return None


# ---------------------------------------------------------------------------
# Live download progress interception (GitHub issue #207)
# ---------------------------------------------------------------------------

ProgressNotification = Callable[[float, str], None]
# FFF-style progress callback: (fraction 0.0-1.0, story url).

_PROGRESS_PATCH_MARKER = "_automatedfanfic_progress_patch"

_progress_local = threading.local()
_get_story_patch_lock = threading.Lock()
_get_story_patch_attempted = False


def _current_progress_sink() -> ProgressNotification | None:
    """Return the progress sink registered for the current thread, if any."""
    return getattr(_progress_local, "progress_sink", None)


def register_progress_sink(sink: ProgressNotification) -> None:
    """Register a progress sink for the calling thread's next FFF download.

    The sink is stored thread-locally, so concurrent downloads in other worker
    threads are unaffected. First use installs the idempotent,
    signature-checked ``BaseSiteAdapter.getStory`` interception; if the
    FanFicFare API has moved on, registration still succeeds and progress is
    simply never reported (the dashboard falls back to its indeterminate bar).
    """
    _ensure_get_story_patched()
    _progress_local.progress_sink = sink


def clear_progress_sink() -> None:
    """Clear the calling thread's progress sink (idempotent)."""
    _progress_local.progress_sink = None


def _make_get_story_wrapper(
    original_get_story: Callable[..., object],
) -> Callable[..., object]:
    """Build a getStory wrapper that forwards chapter notifications to the sink.

    The wrapper is fully transparent when no sink is registered: arguments and
    return value pass through untouched. A caller-supplied ``notification``
    callable is preserved and chained with the sink, and sink exceptions are
    swallowed so a broken sink can never break a download.
    """

    @functools.wraps(original_get_story)
    def wrapper(self: object, *args: object, **kwargs: object) -> object:
        sink = _current_progress_sink()
        if (
            sink is None
            or len(args) > 1
            or (len(args) == 1 and "notification" in kwargs)
        ):
            # No sink, or unexpected/conflicting positional args: pass through unchanged.
            return original_get_story(self, *args, **kwargs)

        def notification(percent: float, url: str) -> None:
            try:
                sink(percent, url)
            except Exception as exc:
                ff_logging.log_debug(f"\tProgress callback failed: {exc}")

        existing = args[0] if len(args) == 1 else kwargs.get("notification")
        if existing is not None:
            existing_fn = cast(Callable[[float, str], object], existing)

            def chained(percent: float, url: str) -> None:
                existing_fn(percent, url)
                notification(percent, url)

            effective_notification: Callable[[float, str], None] = chained
        else:
            effective_notification = notification

        if len(args) == 1:
            return original_get_story(self, effective_notification, **kwargs)
        kwargs["notification"] = effective_notification
        return original_get_story(self, **kwargs)

    setattr(wrapper, _PROGRESS_PATCH_MARKER, True)
    return wrapper


def _ensure_get_story_patched() -> None:
    """Install the getStory interception exactly once, guarded by FFF's API shape.

    If FanFicFare renames ``BaseSiteAdapter``/``getStory`` or changes the
    notification parameter, this silently gives up: downloads keep working and
    the dashboard shows no percentage.
    """
    global _get_story_patch_attempted
    if _get_story_patch_attempted:
        return
    with _get_story_patch_lock:
        if _get_story_patch_attempted:
            return
        _get_story_patch_attempted = True
        try:
            adapter_cls = fff_base_adapter.BaseSiteAdapter
            original_get_story = adapter_cls.getStory
            if getattr(original_get_story, _PROGRESS_PATCH_MARKER, False):
                return
            params = list(inspect.signature(original_get_story).parameters.values())
            if len(params) < 2 or params[1].name != "notification":
                ff_logging.log_debug(
                    "\tProgress reporting disabled: FanFicFare getStory signature changed"
                )
                return
        except Exception as exc:
            ff_logging.log_debug(f"\tProgress reporting disabled: {exc}")
            return
        adapter_cls.getStory = _make_get_story_wrapper(original_get_story)


# ---------------------------------------------------------------------------
# Configuration and URL helpers
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=64)
def extract_output_filename_template(ini_text: str, site: str | None = None) -> str:
    """Return the filename-only portion of the user's output_filename template.

    Mirrors FanFicFare's config priority: [overrides] > [site-domain] > [defaults].
    ``site`` is the fanfic.site value (e.g. ``archiveofourown``) used to find
    a matching ini section (e.g. ``[archiveofourown.org]``) so per-site filename
    customisations are respected.

    Any directory prefix in the template is stripped — we control the directory;
    the user controls the filename pattern.

    Falls back to a sensible default if the setting is absent or unparseable.
    """
    _DEFAULT = "${title}-${siteabbrev}_${storyId}.epub"
    if not ini_text:
        return _DEFAULT

    sections_to_check = ["overrides"]

    try:
        parser = configparser.RawConfigParser(strict=False)
        parser.read_string(ini_text)

        if site:
            site_lower = site.lower()
            for section in parser.sections():
                if (
                    section not in ("overrides", "defaults")
                    and site_lower in section.lower()
                ):
                    sections_to_check.append(section)
                    break

        sections_to_check.append("defaults")

        for section in sections_to_check:
            try:
                template = parser.get(section, "output_filename")
                return template.rsplit("/", 1)[-1]
            except configparser.NoSectionError, configparser.NoOptionError:
                continue
    except Exception:
        pass
    return _DEFAULT


def resolve_fanficfare_user_agent(
    target_url: str,
    passed_defaultsini: str | None,
    passed_personalini: str,
    options: optparse.Values,
) -> str:
    """Resolve the effective User-Agent for target_url according to FanFicFare configuration."""
    if not target_url:
        return antibot.DEFAULT_USER_AGENT
    try:
        resolved_opts = copy.copy(options)
        conf = fff_cli.get_configuration(
            target_url,
            passed_defaultsini=passed_defaultsini,
            passed_personalini=passed_personalini,
            options=resolved_opts,
        )
        adapter = fff_adapters.getAdapter(conf, target_url)
        ua = adapter.getConfig("user_agent")
        if ua and ua.strip():
            return ua.strip()
    except Exception as e:
        ff_logging.log_debug(
            f"Could not resolve FFF user_agent for {target_url} ({e}); using default browser UA"
        )
    return antibot.DEFAULT_USER_AGENT


def resolve_target_url(
    fanfic: fanfic_info.FanficInfo,
    path_or_url: str,
    captured_output: str,
) -> str:
    """Resolve the HTTP(S) URL for FanFicFare execution or probing."""
    raw_url = getattr(fanfic, "url", "")
    if raw_url and not raw_url.endswith(".epub"):
        return url_utils.normalize_url(raw_url)
    if captured_output:
        match = re.search(r"URL:\s*(https?://[^\s,]+)", captured_output)
        if match:
            return match.group(1).strip()
    if path_or_url and not path_or_url.endswith(".epub"):
        return url_utils.normalize_url(path_or_url)
    return ""


def clean_fff_message(msg: str) -> str:
    """
    Clean up FanFicFare error/warning message strings for logging and user-facing display.

    Removes absolute temporary directory paths (e.g. '/tmp/tmp.../story.epub already contains...')
    so that only the epub basename and relevant error context are presented.
    """
    cleaned = msg.strip()
    cleaned = re.sub(
        r"^(?:[a-zA-Z]:[\\/]|/)(?:.*?[\\/])?([^\\/\n]+\.epub\b)", r"\1", cleaned
    )
    return cleaned


def run_fanficfare_download(
    path_or_url: str,
    options: optparse.Values,
    passed_defaultsini: str | None,
    passed_personalini: str,
    site_key: str,
) -> tuple[FanFicFareResult, str]:
    """Execute a single FanFicFare download attempt with stdout capture, error detection, and cookie persistence."""
    result = FanFicFareResult()

    def warn_callback(msg: str) -> None:
        msg_str = clean_fff_message(str(msg))
        ff_logging.log(f"\tFanFicFare warn: {msg_str}")
        if regex_parsing.check_failure_from_message(msg_str):
            if msg_str not in result.failure_messages:
                result.failure_messages.append(msg_str)
        elif regex_parsing.check_forceable_from_message(msg_str):
            if msg_str not in result.forceable_messages:
                result.forceable_messages.append(msg_str)

    def fail_callback(msg: str) -> None:
        msg_str = clean_fff_message(str(msg))
        ff_logging.log_failure(f"\tFanFicFare fail: {msg_str}")
        if msg_str not in result.failure_messages:
            result.failure_messages.append(msg_str)

    tl_stdout = thread_stdout.ensure_tl_stdout()
    impersonation.install_impersonated_session()
    captured_output = ""
    try:
        with tl_stdout.capture() as captured_buf:
            try:
                fff_cli.do_download(
                    path_or_url,
                    options,
                    passed_defaultsini=passed_defaultsini,
                    passed_personalini=passed_personalini,
                    warn=warn_callback,
                    fail=fail_callback,
                )
            finally:
                captured_output = captured_buf.getvalue()
    except Exception as e:
        result.exception = e
        result.traceback = traceback.format_exc()
        ff_logging.log_failure(f"\tFanFicFare raised exception: {e}")
    finally:
        updated_cookiejar = vars(options).get("cookiejar")
        if updated_cookiejar is not None and site_key:
            cookies.set_site_cookiejar(site_key, updated_cookiejar)

    if captured_output:
        has_extracted_failure = False
        has_extracted_forceable = False
        for raw_line in captured_output.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            cleaned = clean_fff_message(line)
            if regex_parsing.check_failure_from_message(line):
                ff_logging.log_failure(f"\tFanFicFare error: {cleaned}")
                if cleaned not in result.failure_messages:
                    result.failure_messages.append(cleaned)
                has_extracted_failure = True
            elif regex_parsing.check_forceable_from_message(line):
                ff_logging.log(f"\tFanFicFare forceable: {cleaned}")
                if cleaned not in result.forceable_messages:
                    result.forceable_messages.append(cleaned)
                has_extracted_forceable = True
            else:
                ff_logging.log_debug(f"\tFanFicFare stdout: {line}")

        if not has_extracted_failure and regex_parsing.check_failure_from_message(
            captured_output
        ):
            cleaned_full = clean_fff_message(captured_output.strip())
            ff_logging.log_failure(f"\tFanFicFare error: {cleaned_full}")
            if cleaned_full not in result.failure_messages:
                result.failure_messages.append(cleaned_full)
        elif not has_extracted_forceable and regex_parsing.check_forceable_from_message(
            captured_output
        ):
            cleaned_full = clean_fff_message(captured_output.strip())
            ff_logging.log(f"\tFanFicFare forceable: {cleaned_full}")
            if cleaned_full not in result.forceable_messages:
                result.forceable_messages.append(cleaned_full)

    return result, captured_output


# ---------------------------------------------------------------------------
# Public API: direct Python API execution
# ---------------------------------------------------------------------------


def _load_ini_files(cdb: calibre_info.CalibreInfo) -> tuple[str | None, str]:
    """Load defaults.ini and personal.ini contents using the shared cache."""
    passed_defaultsini: str | None = None
    if not cdb.default_ini:
        ff_logging.log_debug("\tdefaults.ini: path not configured")
    elif not Path(cdb.default_ini).is_file():
        ff_logging.log(
            f"\tdefaults.ini: path configured ({cdb.default_ini}) but file does not exist",
            "WARNING",
        )
    else:
        try:
            passed_defaultsini = read_ini_file_cached(Path(cdb.default_ini))
            if passed_defaultsini is None:
                passed_defaultsini = Path(cdb.default_ini).read_text(encoding="utf-8")
            ff_logging.log_debug(
                f"\tdefaults.ini: loaded {len(passed_defaultsini)} bytes from {cdb.default_ini}"
            )
        except Exception as e:
            ff_logging.log(
                f"Could not read defaults.ini ({cdb.default_ini}): {e}", "WARNING"
            )

    if passed_defaultsini is None:
        try:
            defaults_path = Path(fff_cli.__file__).parent / "defaults.ini"
            if defaults_path.is_file():
                passed_defaultsini = defaults_path.read_text(encoding="utf-8")
        except Exception:
            pass

    personal_ini_base = ""
    if not cdb.personal_ini:
        ff_logging.log_debug(
            "\tpersonal.ini: path not configured — running with FanFicFare defaults"
        )
    elif not Path(cdb.personal_ini).is_file():
        ff_logging.log(
            f"\tpersonal.ini: path configured ({cdb.personal_ini}) but file does not exist",
            "WARNING",
        )
    else:
        try:
            cached_personal = read_ini_file_cached(Path(cdb.personal_ini))
            personal_ini_base = (
                cached_personal
                if cached_personal is not None
                else Path(cdb.personal_ini).read_text(encoding="utf-8")
            )
            ff_logging.log_debug(
                f"\tpersonal.ini: loaded {len(personal_ini_base)} bytes from {cdb.personal_ini}"
            )
        except Exception as e:
            ff_logging.log(
                f"Could not read personal.ini ({cdb.personal_ini}): {e}", "WARNING"
            )

    return passed_defaultsini, personal_ini_base


def probe_story_metadata(
    cdb: calibre_info.CalibreInfo,
    fanfic: fanfic_info.FanficInfo,
) -> MetadataProbeResult:
    """
    Fetch only story metadata via FanFicFare without downloading chapters or
    exporting any EPUB from Calibre.

    Reuses the user's defaults.ini/personal.ini, site cookies, Anubis session,
    and impersonated HTTP session, while forcing ``meta_from_last_chapter`` and
    ``check_next_chapter`` to ``false`` in ``[overrides]`` so unchanged checks
    only fetch the story header page.
    """
    target_url = resolve_target_url(fanfic, fanfic.url, "")
    if not target_url:
        return MetadataProbeResult(error="No target URL provided for metadata probe")

    passed_defaultsini, personal_ini_base = _load_ini_files(cdb)
    default_ua_fallback = f"[defaults]\nuser_agent: {antibot.DEFAULT_USER_AGENT}\n\n"
    passed_personalini = default_ua_fallback + personal_ini_base

    argv = ["--non-interactive"]
    if ff_logging.is_verbose():
        argv.append("--debug")
    parser = fff_cli.mkParser(calibre=False)
    options, _ = parser.parse_args(argv)
    fff_cli.expandOptions(options)

    site_key = getattr(fanfic, "site", "") or ""
    cached_cookiejar = cookies.get_site_cookiejar(site_key, personal_ini_base)

    if antibot.is_site_anubis_protected(site_key):
        effective_user_agent = resolve_fanficfare_user_agent(
            target_url,
            passed_defaultsini,
            passed_personalini,
            options,
        )
        cookiejar = antibot.ensure_anubis_session(
            site=site_key,
            url=target_url,
            user_agent=effective_user_agent,
            cookiejar=cast(LWPCookieJar | None, cached_cookiejar),
        )
        options.cookiejar = cookiejar
        cookies.set_site_cookiejar(site_key, cookiejar)
    elif cached_cookiejar is not None:
        options.cookiejar = cached_cookiejar

    impersonation.install_impersonated_session()
    try:
        configuration = fff_cli.get_configuration(
            target_url,
            passed_defaultsini=passed_defaultsini,
            passed_personalini=passed_personalini,
            options=options,
        )
        if not configuration.has_section("overrides"):
            configuration.add_section("overrides")
        configuration.set("overrides", "meta_from_last_chapter", "false")
        configuration.set("overrides", "check_next_chapter", "false")

        adapter = fff_adapters.getAdapter(configuration, target_url)
        story = adapter.getStoryMetadataOnly()

        num_chapters = _parse_probe_chapters(story.getMetadata("numChapters"))
        if num_chapters is None:
            num_chapters = _parse_probe_chapters(story.getMetadataRaw("numChapters"))

        date_updated = _parse_probe_date(story.getMetadata("dateUpdated"))
        if date_updated is None:
            date_updated = _parse_probe_date(story.getMetadataRaw("dateUpdated"))

        raw_status = story.getMetadata("status")
        status = (
            raw_status.strip()
            if isinstance(raw_status, str) and raw_status.strip()
            else None
        )

        raw_title = story.getMetadata("title")
        title = (
            raw_title.strip()
            if isinstance(raw_title, str) and raw_title.strip()
            else None
        )

        return MetadataProbeResult(
            num_chapters=num_chapters,
            date_updated=date_updated,
            status=status,
            title=title,
        )
    except fff_exceptions.StoryDoesNotExist as exc:
        ff_logging.log_debug(
            f"\tMetadata probe: story does not exist ({target_url}): {exc}"
        )
        return MetadataProbeResult(
            story_deleted=True,
            error=str(exc) or "Story does not exist",
            exception=exc,
        )
    except Exception as exc:
        ff_logging.log_debug(f"\tMetadata probe failed for {target_url}: {exc}")
        return MetadataProbeResult(
            error=str(exc) or type(exc).__name__,
            exception=exc,
        )
    finally:
        updated_cookiejar = vars(options).get("cookiejar")
        if updated_cookiejar is not None and site_key:
            cookies.set_site_cookiejar(site_key, updated_cookiejar)


def execute_fanficfare_direct(
    cdb: calibre_info.CalibreInfo,
    fanfic: fanfic_info.FanficInfo,
    path_or_url: str,
    temp_dir: str,
) -> FanFicFareResult:
    """
    Execute a FanFicFare download/update directly via the Python API.

    Replaces the subprocess-based execute_command() approach for lower
    per-download overhead. Uses fanficfare.cli.do_download() with custom
    warn/fail callbacks to intercept structured error conditions, and a
    thread-local stdout proxy to catch print()-based messages
    (equal_chapters, failed_login).

    Args:
        cdb: Calibre configuration (update_method, ini file paths, etc.).
        fanfic: Fanfiction task being processed.
        path_or_url: Epub file path for updates, or story URL for new downloads.
        temp_dir: Temporary working directory; epub output is directed here.

    Returns:
        FanFicFareResult containing classified failure, forceable messages,
        target_url, effective_user_agent, and captured stdout.
    """
    passed_defaultsini, personal_ini_base = _load_ini_files(cdb)

    output_dir = Path(temp_dir).as_posix()
    _filename_template = extract_output_filename_template(
        personal_ini_base, fanfic.site
    )
    output_override = (
        f"\n[overrides]\noutput_filename: {output_dir}/{_filename_template}\n"
    )

    default_ua_fallback = f"[defaults]\nuser_agent: {antibot.DEFAULT_USER_AGENT}\n\n"
    passed_personalini = default_ua_fallback + personal_ini_base + output_override

    # Parse argv-equivalent flags through FanFicFare's own option parser so
    # all defaults and validation logic are applied correctly.
    argv = build_argv(cdb, fanfic)
    parser = fff_cli.mkParser(calibre=False)
    options, _ = parser.parse_args(argv)
    fff_cli.expandOptions(options)

    site_key = getattr(fanfic, "site", "") or ""
    cached_cookiejar = cookies.get_site_cookiejar(site_key, personal_ini_base)
    target_url = resolve_target_url(fanfic, path_or_url, "")

    effective_user_agent = resolve_fanficfare_user_agent(
        target_url,
        passed_defaultsini,
        passed_personalini,
        options,
    )

    if antibot.is_site_anubis_protected(site_key):
        cookiejar = antibot.ensure_anubis_session(
            site=site_key,
            url=target_url,
            user_agent=effective_user_agent,
            cookiejar=cast(LWPCookieJar | None, cached_cookiejar),
        )
        options.cookiejar = cookiejar
        cookies.set_site_cookiejar(site_key, cookiejar)
    elif cached_cookiejar is not None:
        options.cookiejar = cached_cookiejar

    ff_logging.log(f"Executing FanFicFare directly: {path_or_url}")

    result, captured_output = run_fanficfare_download(
        path_or_url,
        options,
        passed_defaultsini,
        passed_personalini,
        site_key,
    )

    # Attach contextual metadata for caller / pipeline inspection
    result.captured_output = captured_output
    if not target_url and captured_output:
        target_url = resolve_target_url(fanfic, path_or_url, captured_output)
    result.target_url = target_url
    result.effective_user_agent = (
        effective_user_agent
        if effective_user_agent != antibot.DEFAULT_USER_AGENT or not target_url
        else resolve_fanficfare_user_agent(
            target_url,
            passed_defaultsini,
            passed_personalini,
            options,
        )
    )

    return result


def build_argv(
    cdb: calibre_info.CalibreInfo,
    fanfic: fanfic_info.FanficInfo,
) -> list[str]:
    """
    Build the FanFicFare options argv equivalent to construct_fanficfare_command().

    Does NOT include the target URL/path — that is passed separately to
    do_download() as its first positional argument.
    """
    update_method = cdb.update_method
    is_force_behavior = (
        fanfic.behavior == "force" and update_method != "update_no_force"
    )

    argv: list[str] = []

    if update_method == "update_always" and not is_force_behavior:
        argv.append("-U")
    elif update_method in ("force", "force_override") or is_force_behavior:
        argv.extend(["-u", "--force"])
    else:
        argv.append("-u")

    argv.extend(["--update-cover", "--non-interactive"])

    if ff_logging.is_verbose():
        argv.append("--debug")

    return argv


def get_fanficfare_version() -> str:
    """Return the installed FanFicFare version via importlib.metadata."""
    try:
        return importlib.metadata.version("fanficfare")
    except Exception as e:
        ff_logging.log(f"Failed to get FanFicFare version: {e}", "WARNING")
        return f"Error: {e}"
