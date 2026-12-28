# AutomatedFanfic
Automated Fanfiction Download using FanFicFare

AutomatedFanfic is a multi-threaded, parallel fanfiction downloader and library manager. It monitors email (IMAP) for fanfiction updates, downloads and updates e-books using FanFicFare across 100+ sites, organizes libraries via Calibre (supporting both local `calibredb` and remote Calibre Content Server over HTTP), dispatches multi-service alerts via Apprise, and provides a real-time web monitoring dashboard and Model Context Protocol (MCP) server.

[FanFicFare](https://github.com/JimmXinu/FanFicFare)

[Dockerhub Link](https://hub.docker.com/r/mrtyton/automated-ffdl)

- [AutomatedFanfic](#automatedfanfic)
  - [Platform Support](#platform-support)
  - [Docker Image Variants](#docker-image-variants)
  - [Site Support](#site-support)
  - [Repeats](#repeats)
  - [Calibre Setup](#calibre-setup)
  - [Execution](#execution)
    - [How to Install - Docker](#how-to-install---docker)
    - [How to Run - Non-Docker](#how-to-run---non-docker)
  - [Configuration](#configuration)
    - [Environment Variable Overrides](#environment-variable-overrides)
    - [Email](#email)
    - [Calibre](#calibre)
    - [Retry and Hail-Mary Protocol](#retry-and-hail-mary-protocol)
    - [Pushbullet](#pushbullet)
    - [Apprise](#apprise)
    - [Web Dashboard](#web-dashboard)
    - [Process Management](#process-management)
    - [Library Update Poller](#library-update-poller)
  - [Anti-Bot & FlareSolverr](#anti-bot--flaresolverr)
  - [Model Context Protocol (MCP)](#model-context-protocol-mcp)

## Platform Support

This Docker image supports multi-platform deployment:

- **linux/amd64** (x86_64): Uses official Calibre binaries for optimal performance
- **linux/arm64** (ARM64): Uses system package manager Calibre installation

The image automatically detects the target architecture during build and configures Calibre appropriately. Both platforms provide full functionality, though x86_64 may have slightly newer Calibre versions due to using official releases.

## Docker Image Variants

AutomatedFanfic publishes two image flavors on Docker Hub (`mrtyton/automated-ffdl`):

| Variant | Tag Examples | Typical Size | Included Components | Best For |
|---|---|---|---|---|
| **Standalone** *(default)* | `:latest`<br>`:standalone`<br>`:<version>`<br>`:<version>-standalone` | ~300 MB | FanFicFare, Web UI, Full local `calibredb` CLI binaries & Qt runtime | Local library files (`/data/calibre`), direct filesystem mounts, or all-in-one containers |
| **Slim** | `:slim`<br>`:<version>-slim` | ~85 MB | FanFicFare, Web UI, native HTTP client | Remote Calibre Content Server (`http://` or `https://` in `calibre.path`), Kubernetes, or low-memory VPS instances |

### Which variant should you choose?

- **Use Standalone (`mrtyton/automated-ffdl:latest`)** if your Calibre library lives on the same host or filesystem share and you set `calibre.path = "/books/Calibre"` (a local folder containing `metadata.db`). The standalone image includes the complete `calibredb` CLI suite and can manipulate local Calibre databases directly.
- **Use Slim (`mrtyton/automated-ffdl:slim`)** if your Calibre instance runs on a separate machine, NAS, or container (e.g. `linuxserver/calibre` or `calibre-web`) and you connect over HTTP:
  ```toml
  [calibre]
  path = "http://192.168.1.50:8080/#MyLibrary"
  username = "calibre_user"
  password = "secret_password"
  ```
  The **Slim** image strips the entire ~190 MB Calibre desktop binary package and uses the native `CalibreHttpClient` to interact with Calibre's REST/Content Server API directly over HTTP/HTTPS (supporting HTTP Digest Auth, Basic Auth, and reverse proxies). Because it has no dependency on Calibre's release binaries, pulling and updating the slim image is significantly faster and uses less disk and RAM.

## Site Support

AutomatedFanfic supports any website supported by [FanFicFare](https://github.com/JimmXinu/FanFicFare) (over 100+ archives). The site catalog is automatically built at startup from FanFicFare's installed adapters.

**Concurrency & Domain Locking:**
Downloads run in parallel across a managed worker pool. To respect archive rate limits and avoid IP bans, the system enforces a strict **Domain Locking** politeness policy: multiple workers can process downloads concurrently across different archives, but no two workers will ever query the same site domain simultaneously.

**Series & Collection Expansion:**
In addition to individual story URLs, AutomatedFanfic automatically detects and expands **series and collection URLs** across any supported sites that provide them (including Archive of Our Own (AO3), eFiction-based archives, Twisting the Hellmouth, and any FanFicFare adapter implementing series/collection extraction). When a series or collection link is received via email or manual entry, all constituent stories are automatically extracted, deduplicated, and queued for download.

## Repeats

AutomatedFanfic includes an automatic retry system with incremental backoff and an optional Hail-Mary protocol to overcome temporary archive outages or server instability (such as AO3 maintenance or Cloudflare rate limits). All retry thresholds are fully configurable in `config.toml` (see [Retry and Hail-Mary Protocol](#retry-and-hail-mary-protocol)):

1. **Normal Retries (Configurable)**: Failed downloads wait with linearly increasing backoff delays (1 minute after the 1st failure, 2 minutes after the 2nd, 3 minutes after the 3rd, etc.). By default, it will retry up to **11 times** (configurable from 1 to 50 via `[retry] max_normal_retries`).
2. **Hail-Mary Protocol**: When enabled (`[retry] hail_mary_enabled = true`, default), exhausting normal retries activates a final Hail-Mary attempt after an extended cooldown (default **12 hours**, configurable from 0.1 to 168 hours via `[retry] hail_mary_wait_hours`). This attempt automatically applies a forced update (`--force`) to resolve metadata bugs or chapter mismatches. If disabled, downloads permanently fail immediately after exhausting normal retries.
3. **Notifications**: If notifications are enabled, a failure notification is sent when normal retries are exhausted before the Hail-Mary wait begins. If the Hail-Mary attempt later succeeds, a success notification is dispatched.

**Special Case - Force Requests with `update_no_force`:**
If `update_method` is set to `"update_no_force"` and a force update is requested (either automatically detected or manually triggered), the force request is ignored and the story is processed as a normal update. If the final Hail-Mary attempt fails under these conditions, a special notification will be sent explaining that the force request was ignored due to the `update_no_force` setting.

## Calibre Setup

1. Setup the Calibre Content Server. Instructions can be found on the [calibre website](https://manual.calibre-ebook.com/server.html)
2. Make note of the IP address, Port and Library for the server. If needed, also make note of the Username and Password.

## Execution

### How to Install - Docker

1. Install the docker image:
   - For standalone (local library / calibredb): `docker pull mrtyton/automated-ffdl:latest`
   - For slim (remote Calibre server over HTTP): `docker pull mrtyton/automated-ffdl:slim`
   - Both variants support x86_64 and ARM64 architectures; Docker will automatically pull the correct architecture for your platform.
2. Map the `/config` volume to a directory on your host containing your `config.toml` (copy `root/config.default/config.toml` from this repository as a starting template) and optional `personal.ini`.
3. Map the `/data` volume for persistent database storage (`history.db`) and persistent log files (`automatedfanfic.log`). This enables automatic recovery of in-flight and interrupted downloads upon restart and powers the history and live dashboard.
4. If you want to use the web dashboard, map port `8080` (or your configured port) and set `enabled = true` in the `[web]` section of `config.toml`.

**Docker Run Example:**
```bash
docker run -d \
  --name automated-ffdl \
  -v /path/to/config:/config \
  -v /path/to/data:/data \
  -p 8080:8080 \
  mrtyton/automated-ffdl
```

**Docker Compose Example:**
```yaml
services:
  automated-ffdl:
    image: mrtyton/automated-ffdl
    container_name: automated-ffdl
    volumes:
      - /path/to/config:/config
      - /path/to/data:/data
    ports:
      - "8080:8080"
    restart: unless-stopped
```

**Volumes:**
| Volume | Purpose |
|---|---|
| `/config` | Configuration files (`config.toml`, `personal.ini`) |
| `/data` | Persistent data (`history.db` for task state/recovery and `automatedfanfic.log` for logs) |

**Ports:**
| Port | Purpose |
|---|---|
| `8080` | Web dashboard (only needed if `[web] enabled = true`) |

### How to Run - Non-Docker

1. Make sure that you have calibre, and more importantly [calibredb](https://manual.calibre-ebook.com/generated/en/calibredb.html) installed on the system that you're running the script on. `calibredb` should be installed standard when you install calibre.
2. Install [Python 3.15+](https://www.python.org/downloads/) (Python 3.15 or newer is required)
3. Clone the Repo
4. Create a virtual environment: `python3 -m venv /path/to/repo/.venv`
5. Activate the virtual environment: `source /path/to/repo/.venv/bin/activate` (Linux/macOS) or `.venv\Scripts\activate` (Windows)
6. For production use: `python -m pip install -r requirements.txt`
   For development (includes testing tools): `python -m pip install -r requirements-dev.txt`
   *(FanFicFare and all runtime dependencies are included automatically in `requirements.txt`)*
7. Fill out the `config.toml` file (copy from `root/config.default/config.toml` as a template)
8. Navigate to `root/app` and run `python fanficdownload.py`
9. To exit the virtual environment when done: `deactivate`

A `run.sh` example script is included in the repo root for running the app from a virtual environment on Linux/macOS.

## Configuration

The config file is a [TOML](https://toml.io/en/) file that contains the script's specific options.

**Hot-Reload Support:**
Most configuration fields are applied immediately — no Docker restart required. Changes saved via the web dashboard (or directly to `config.toml`) take effect at the next processing cycle:

| Reload behavior | Fields |
|---|---|
| **Immediate (hot)** | All `[email]` fields (toggling `enabled` parks/resumes the EmailWatcher live), plus `[calibre]`, `[pushbullet]`, `[apprise]`, `[retry]`, `[process]`, `[library_poller]` fields |
| **Web server restart** | `web.host`, `web.port` (the web dashboard restarts automatically — no container restart needed) |
| **App restart required** | `process.restart_delay`, `process.enable_monitoring`, `process.worker_timeout`, `process.signal_timeout` (read once at startup) |

### Environment Variable Overrides

AutomatedFanfic supports environment variable overrides using the `FFDL_` prefix. This is useful for Docker Compose/Kubernetes deployments where you want to inject secrets (like passwords) without storing them directly in `config.toml`. AutomatedFanfic also automatically reads from a local `.env` file in the working directory if present.

Environment values (from environment variables or `.env` files) are applied **after** loading `config.toml`, so they always take precedence over values in `config.toml`.

**Important:** A valid `config.toml` is still required at startup (at minimum, include required `[email]` and `[calibre]` sections). Environment variables then override individual values.

**Supported key formats:**
- `FFDL_SECTION_FIELD` (single underscore between section and field)
- `FFDL_SECTION__FIELD` (double underscore separator)

Both map to the same nested TOML field path.

**Examples:**
- `FFDL_EMAIL_PASSWORD=super-secret`
- `FFDL_CALIBRE_PATH=/books/Calibre`
- `FFDL_WEB_ENABLED=true`
- `FFDL_WEB_PORT=9090`
- `FFDL_RETRY_HAIL_MARY_WAIT_HOURS=24.0`
- `FFDL_MAX_WORKERS=8`

**List fields:**
- `email.disabled_sites` and `apprise.urls` can be set as comma-separated strings.
- Example: `FFDL_EMAIL_DISABLED_SITES=fanfiction,royalroad`

**Docker Compose example:**
```yaml
services:
  automated-ffdl:
    image: mrtyton/automated-ffdl
    volumes:
      - /path/to/config:/config
      - /path/to/data:/data
    environment:
      - FFDL_EMAIL_PASSWORD=${FFDL_EMAIL_PASSWORD}
      - FFDL_CALIBRE_PASSWORD=${FFDL_CALIBRE_PASSWORD}
      - FFDL_WEB_ENABLED=true
```


### Email

In order for the script to work, you have to fill out the email login information.

```toml
[email]
enabled = true
email = ""
password = ""
server = ""
mailbox = ""
sleep_time = 60
imap_idle = false
disabled_sites = []
```


- `enabled`: Master toggle for email ingest. Defaults to `true`. When set to `false`, the EmailWatcher stops fetching emails and parks — the app still runs (web dashboard, library poller, etc.) — and resumes automatically when the toggle is set back to `true`. Hot-reloadable: no restart required.
- `email`: The email authentication field. Different email providers have different requirements:
  - **Username only** (e.g., `username`): Required by some providers like Gmail
  - **Full email address** (e.g., `username@domain.com`): Required by some providers like mailbox.org
  - Use whichever format your email provider requires for IMAP authentication
- `password`: The password to the email address. It is recommened that you use an app password (Google's page on [App Password](https://support.google.com/accounts/answer/185833?hl=en)), rather than your email's actual password.
- `server`: Address for the email server. For Gmail, this is going to be `imap.gmail.com`. For other web services, you'll have to search for them.
- `mailbox`: Which mailbox to check, such as `INBOX`, for the unread update emails.
- `sleep_time`: How often to check the email account for new updates, in seconds. Default is 60 seconds, but you can make this as often as you want. Recommended that you don't go too fast though, since some email providers will not be happy.
- `imap_idle`: When `true`, uses IMAP IDLE for push-based email notifications instead of polling. This means the script is notified by the server the moment a new email arrives rather than waiting for the next `sleep_time` cycle. Requires an IMAP server that supports the IDLE extension (most modern providers, including Gmail, do). Defaults to `false`.
- `disabled_sites`: A list of site identifiers for which URLs should only trigger notifications without being processed by FanFicFare. Defaults to an empty list `[]` (all sites enabled). When a site is disabled, URLs from that site found in emails will only send a notification and will not be downloaded or processed further.

**Site Identifier Parsing:**
Site identifiers are automatically generated from FanFicFare's supported adapters and use a standardized format. The system extracts the base domain from a fanfiction site URL and converts it to an identifier by:

1. **Domain Extraction**: Takes the main domain from the site (e.g., `www.fanfiction.net` → `fanfiction.net`)
2. **Subdomain Removal**: Removes common subdomains like `www.`, `m.`, `forums.`
3. **Identifier Generation**: Converts the remaining domain to a simple identifier (e.g., `fanfiction.net` → `fanfiction`)

**Common Site Identifiers:**
- `fanfiction` (FanFiction.Net)
- `archiveofourown` (Archive of Our Own)
- `spacebattles` (SpaceBattles Forums)
- `sufficientvelocity` (Sufficient Velocity Forums)
- `questionablequesting` (Questionable Questing Forums)
- `royalroad` (Royal Road)
- `fictionpress` (FictionPress)
- `webnovel` (WebNovel)
- `scribblehub` (ScribbleHub)

**Examples:**
```toml
# Disable FanFiction.Net only (due to access issues)
disabled_sites = ["fanfiction"]

# Disable multiple forum sites
disabled_sites = ["spacebattles", "sufficientvelocity", "questionablequesting"]

# Enable all sites (default)
disabled_sites = []
```

**Backward Compatibility:**
The old `ffnet_disable = true` configuration is automatically converted to `disabled_sites = ["fanfiction"]` when the application starts, so existing configurations will continue to work without changes.

### Calibre

The Calibre information for access and updating.

```toml
[calibre]
path=""
username=""
password=""
personal_ini=""
default_ini=""
update_method="update"
metadata_preservation_mode="remove_add"
update_only=false
```

- `path`: This is the path to your Calibre database or server. It's the location where your Calibre library is stored on your system. This can be either a local filesystem directory containing the Calibre library's `metadata.db` file, or a remote Calibre Content Server URL including the port and library fragment, such as `http://192.168.1.50:8080/#MyLibrary`. This is the only argument that is **required** in this section.
- `username`: If your Calibre database is password protected, this is the username you use to access it.
- `password`: If your Calibre database is password protected, this is the password you use to access it.
- `personal_ini`: This is the path to your [personal INI configuration file](https://github.com/JimmXinu/FanFicFare/wiki/INI-File) for FanFicFare. All user customizations (credentials, filename templates, custom columns) belong here.
- `default_ini`: Optional path to a custom `defaults.ini`. By default, AutomatedFanfic automatically uses the packaged `defaults.ini` kept up-to-date with each FanFicFare release, so you do not need to configure or mount this file.
- `update_method`: Controls how FanFicFare handles story updates. Valid options are described below.
- `metadata_preservation_mode`: Controls how Calibre metadata is preserved during story updates. Valid options are described below.
- `update_only`: When set to `true`, URLs received via email are **only processed if the story already exists in your Calibre library**. New stories that aren't in the library yet are logged and recorded in the history dashboard as abandoned (no notification is sent), but are not downloaded. URLs submitted manually (e.g., via the web dashboard) are **not affected** and are always downloaded. Defaults to `false`.

**Update Method Use Cases:**
- Use `"update"` for normal operation with good performance and minimal server load
- Use `"update_always"` if you want to ensure all stories are always refreshed regardless of apparent changes
- Use `"force"` if you frequently encounter stories that need forced updates to work properly
- Use `"update_no_force"` if you want to prevent any forced updates (useful for being gentler on target websites or avoiding potential issues with forced downloads)

**Metadata Preservation Modes:**

This setting controls how custom metadata (tags, reading progress, custom columns, etc.) is handled when updating existing stories in your Calibre library:

- `"remove_add"` (default): Traditional behavior - removes the old entry and adds the updated story as new. **WARNING**: This will lose ALL custom metadata you've added manually in Calibre (custom columns, tags you added, reading progress, etc.). Only metadata embedded in the EPUB file by FanFicFare is preserved.

- `"preserve_metadata"`: Exports all custom columns before updating, then restores them after adding the updated story. This preserves your custom fields but requires two database operations (remove/add). **Recommended if you use custom columns or manually add metadata.**

- `"add_format"`: Replaces only the EPUB file without touching the database entry. This preserves **ALL** metadata perfectly because it updates the file in-place. This is the fastest and safest option for metadata preservation.

**Which mode should you use?**
- If you **don't** manually add tags, ratings, or use custom columns → Use `"remove_add"` (faster, simpler)
- If you **do** add custom metadata and want maximum safety → Use `"add_format"` (preserves everything)
- If `"add_format"` has issues with your setup → Use `"preserve_metadata"` (fallback option)

**Note:** The `metadata_preservation_mode` only affects **updates to existing stories**. New stories being added for the first time are unaffected by this setting.

**Dynamic Force Behavior:**
The system can automatically trigger force updates in certain circumstances, regardless of your configured `update_method`:

1. **Automatic Force Detection**: When FanFicFare encounters specific error conditions that indicate a force update would resolve the issue, the system automatically sets the story's behavior to "force" and re-queues it for processing. This happens when:
   - There's a chapter count mismatch between the source and your local copy
   - Your local file has been updated more recently than the story (indicating a metadata bug)

2. **Force Request Precedence**: The precedence order for determining whether to use force is:
   - If `update_method` is `"update_no_force"`: Force requests are **always ignored**, even automatic ones
   - If a force is requested (either automatically detected or manually triggered): Uses `--force` flag
   - If `update_method` is `"force"`: Uses `--force` flag
   - If `update_method` is `"update_always"`: Uses `-U` flag
   - Default: Uses `-u` flag for normal updates

3. **Special Cases**:
   - When `update_method` is `"update_no_force"` and a force is requested, the force is ignored and a normal update (`-u`) is performed instead
   - If the final Hail-Mary attempt fails under these conditions, a special notification explains that the force request was ignored

For both the default and personal INI, any changes made to them will take effect during the next update check, it does not require a restart of the script.

### Retry and Hail-Mary Protocol

Configure the retry behavior and Hail-Mary protocol settings:

```toml
[retry]
hail_mary_enabled = true
hail_mary_wait_hours = 12.0
max_normal_retries = 11
resume_uncompleted_on_startup = true
```

- `hail_mary_enabled`: Whether to enable the Hail-Mary protocol (defaults to `true` for backward compatibility). When `false`, stories that reach maximum retry attempts will be permanently failed without the final extended wait attempt.
- `hail_mary_wait_hours`: Hours to wait before attempting the final Hail-Mary retry (defaults to `12.0`). Can be set to any value between 0.1 and 168 hours (1 week). This allows customization for different use cases - you might want 24 or 36 hours for sites with longer outages.
- `max_normal_retries`: Maximum number of normal retry attempts before activating Hail-Mary protocol (defaults to `11`). Normal retries use exponential backoff (1min, 2min, 3min, etc.). Can be set between 1 and 50 attempts.
- `resume_uncompleted_on_startup`: Whether to automatically resume in-flight, waiting, and interrupted downloads from the SQLite history database (`history.db`) upon application or container restart (defaults to `true`). When enabled, any downloads that were queued, waiting in backoff retry, or interrupted mid-download when the container shut down are resumed as fresh attempts (with retry counters reset to 0). This persistence operates in the core application process and works even if the web dashboard is disabled.

**Backward Compatibility:** If this section is omitted from your configuration, the application will use the original behavior: 11 normal retries followed by a 12-hour Hail-Mary attempt.

### Pushbullet

To enable Pushbullet notifications, configure the following in your `config.toml`:

```toml
[pushbullet]
enabled = true
api_key = "YOUR_PUSHBULLET_API_KEY"
device = "OPTIONAL_DEVICE_NICKNAME" # Optional: specify a device
```

These settings will be automatically used by the Apprise notification system to send notifications via Pushbullet. If `enabled` is `true` and an `api_key` is provided, Apprise will use this information.

**Apprise Integration**
The device that is stated here is what you should see in the pushbullet devices name. This is _not_ what Apprise expects, which is the device identifier. Since there is no easy way of getting this without coding, we try to automatically derive it. If it doesn't work (and you've confirmed with --verbose), then leaving this option blank will just send it to the entire device.

### Apprise

This script uses [Apprise](https://github.com/caronc/apprise) to handle all notifications. Apprise is a versatile library supporting a wide variety of services.

**Automatic Pushbullet Integration:**
The Pushbullet configuration in the `[pushbullet]` section (if enabled and an `api_key` is provided) is automatically used by Apprise. You do **not** need to add a separate `pbul://` URL for this primary Pushbullet account in the `[apprise].urls` list below. See above for more information about how it should be configured.

**Additional Notification Services:**
You can configure Apprise to send notifications to other services, or even additional Pushbullet accounts not covered by the main `[pushbullet]` section, by adding their Apprise URLs to the `urls` list in this section.

```toml
[apprise]
# List of additional Apprise URLs for other notification services.
# See https://github.com/caronc/apprise#supported-notifications for a full list.
# Your primary Pushbullet configuration (from the [pushbullet] section) is automatically included if enabled there.
#
# Examples for other services or additional Pushbullet accounts:
# urls = [
#   "discord://WEBHOOK_ID/WEBHOOK_TOKEN",   # For Discord
#   "mailto://USER:PASSWORD@HOST:PORT",     # For Email
#   "pbul://ANOTHER_PUSHBULLET_API_KEY",    # For a secondary Pushbullet account
# ]
urls = []
```

- `urls`: A list of Apprise service URLs for any *additional* notification targets. You can find a comprehensive list of supported services and their URL formats on the [Apprise GitHub page](https://github.com/caronc/apprise#supported-notifications).

### Web Dashboard

AutomatedFanfic includes an optional built-in web dashboard for monitoring downloads, retries, and activity in real time. It is **disabled by default** and must be explicitly enabled.

```toml
[web]
enabled = false
host = "0.0.0.0"
port = 8080
history_db_path = "/data/history.db"
log_file_path = "/data/automatedfanfic.log"
```

- `enabled`: Set to `true` to start the web dashboard server. Defaults to `false`.
- `host`: The address the web server binds to. Use `"0.0.0.0"` to listen on all interfaces (required for Docker), or `"127.0.0.1"` for local-only access.
- `port`: The port the web server listens on (1–65535). Defaults to `8080`.
- `history_db_path`: Path to the SQLite database file used for storing download history, retry events, email checks, notifications, and persistent task state across container restarts. Defaults to `"/data/history.db"` (the `/data` Docker volume). Runs in the core application process and remains active even when `web.enabled = false`.
- `log_file_path`: Path to the persistent rotating log file used for log streaming and persistent troubleshooting. Defaults to `"/data/automatedfanfic.log"`.

**Dashboard Features:**
- **Live Dashboard**: Real-time view of active downloads, waiting retries, queue depths, and process status with consolidated story cards for multi-attempt downloads
- **Queue Controls**: Cancel active or queued downloads, trigger immediate retries for individual waiting URLs, or retry all waiting items with one click
- **Daemon Management**: Bounce and restart individual background daemons (EmailWatcher, Coordinator, Supervisor, WebServer) without container restarts
- **Interactive `personal.ini` Editor**: Visual editor with section bubbles, directive autocomplete, FanFicFare reference lookups, and one-click FlareSolverr proxy toggle
- **Live Config Editor**: Edit `config.toml` directly from the browser with instant hot-reload for supported fields
- **Story Diagnostics**: Comprehensive story autopsy modal inspecting active state, Calibre book records, retry history, and relevant logs
- **Log Streaming & Search**: Real-time unified log viewer with component filtering, attempt-block collapsing, and persistent file log fallback
- **Activity Feed & History**: Searchable, paginated history of all downloads, retries, email checks, and notifications — with source badges (`Email`, `Poller`, `Manual`) showing where each download originated
- **Library Poller View**: Per-site daily check budgets, currently active probes, tier breakdowns with hover tooltips, **Up Next** scheduled checks (with detected posting schedules), **Recently Checked** outcomes, and one-click **Sync Now**
- **Add URLs**: Manually inject individual fanfiction URLs or full series/collection links with optional force update

**Docker Setup:**

To use the web dashboard in Docker, you need to:
1. Set `enabled = true` in the `[web]` section of your `config.toml`
2. Map the `/data` volume for persistent history storage
3. Map the dashboard port

```bash
docker run -d \
  -v /path/to/config:/config \
  -v /path/to/data:/data \
  -p 8080:8080 \
  mrtyton/automated-ffdl
```

If you change the `port` in `config.toml`, update the Docker port mapping accordingly (e.g., `-p 9999:9999` for `port = 9999`).

**Non-Docker Setup:**

For non-Docker usage, set `host = "127.0.0.1"` to restrict access to localhost, and set `history_db_path` to a writable path on your filesystem (e.g., `"./data/history.db"`).

**Homepage (gethomepage.dev) Widget:**

The web dashboard exposes a widget-friendly endpoint at `/api/widget` for use with [Homepage](https://gethomepage.dev/)'s [Custom API widget](https://gethomepage.dev/widgets/services/customapi/). Use two widget entries under the same service group for a Sonarr-style layout with stat counters and an active downloads list:

```yaml
- AutomatedFanfic:
    icon: mdi-book-open-variant
    href: http://your-host:8080
    widget:
      type: customapi
      url: http://your-host:8080/api/widget
      mappings:
        - field: active_downloads
          label: Active
          format: number
        - field: queued
          label: Queued
          format: number
        - field: waiting_retry
          label: Retrying
          format: number
        - field: total_completed
          label: Completed
          format: number
- AutomatedFanfic Queue:
    widget:
      type: customapi
      url: http://your-host:8080/api/widget
      display: dynamic-list
      mappings:
        items: active
        name: title
        label: site
        limit: 5
```

Replace `your-host:8080` with the address and port of your AutomatedFanfic instance.

**Healthcheck and Monitoring API Endpoints:**

When the web dashboard is enabled (`[web] enabled = true`), the server exposes standardized API endpoints suitable for Docker health checks, Kubernetes probes, and monitoring tools:
- `GET /api/health`: Basic JSON status (`{"status": "ok"}`) returning HTTP 200 when the web server is responsive. Ideal for Docker container `HEALTHCHECK`:
  ```bash
  # Example container health check
  curl -f http://localhost:8080/api/health || exit 1
  ```
- `GET /api/status`: Returns high-level system state, process statuses (Supervisor, EmailWatcher, Coordinator, WorkerPool), and active queue depths.
- `GET /api/version`: Returns runtime versions of the host/container OS, Python runtime, Calibre, FanFicFare, and Apprise.

### Process Management

Fine-grained control over worker pool sizing, process health monitoring, and restart behavior.

```toml
[process]
max_workers = 8
shutdown_timeout = 30.0
health_check_interval = 60.0
auto_restart = true
max_restart_attempts = 3
restart_delay = 5.0
enable_monitoring = true
signal_timeout = 10.0
# worker_timeout = 300.0
```

- `max_workers`: Controls the maximum number of simultaneous system processes/threads (workers + support processes). Defaults to system CPU count. A portion of this budget is reserved for internal support processes (email watcher, coordinator, etc.), so the actual number of download worker threads is `max_workers - 4`. Minimum effective pool is 1 worker thread. Changing this via the dashboard scales the pool immediately without restart.
- `shutdown_timeout`: Seconds to wait for processes to exit gracefully before force-terminating them (1–300, default `30.0`).
- `health_check_interval`: How often (in seconds) the process monitor checks whether worker processes are still alive (0.1–600, default `60.0`).
- `auto_restart`: When `true`, automatically restarts any process that crashes unexpectedly. Default `true`.
- `max_restart_attempts`: How many times a crashed process will be restarted before it is permanently stopped (0–10, default `3`).
- `restart_delay`: Seconds to wait before restarting a failed process (0–60, default `5.0`).
- `enable_monitoring`: When `false`, disables the health monitoring thread entirely. Default `true`.
- `signal_timeout`: Timeout in seconds to wait for signal handling completion (1–60, default `10.0`).
- `worker_timeout`: Optional timeout in seconds for individual worker download operations (minimum `30.0`; disabled by default).

All `[process]` fields support hot-reload.

### Library Update Poller

When an archive's email update alerts stop working (such as FanFiction.net email outages), the **Library Update Poller** can proactively check `In-Progress` stories already in your Calibre library without hammering the site or tripping Cloudflare/FlareSolverr limits.

**How it works:**
- **Calibre Bulk Sync & INI Auto-Detection:** Periodically queries Calibre (via HTTP Content Server or `calibredb`) for `In-Progress` stories on each enabled site. Status tags (`In-Progress`, `Completed`, `Oneshot`) are automatically derived from your FanFicFare `personal.ini` / `defaults.ini` unless explicitly overridden.
- **Lightweight Metadata-Only Probes:** Checks flow through the normal `Coordinator` → `url_worker` pipeline (preserving Domain Locking, `personal.ini`, cookies, and FlareSolverr sessions, while yielding to real email/manual downloads). Workers fetch only remote story metadata without exporting EPUBs from Calibre, and only run the full download/Calibre update/notification pipeline when a new chapter, newer update date, or `Completed` status change is detected.
- **Schedule-Aware Prediction (`+6h` Buffer):** Analyzes each story's rolling download history to detect repeating posting schedules — single or multi-day weekday patterns (e.g. `Sat`, `Tue/Thu`, `Mon/Wed/Fri`) plus typical posting hour, or multi-week cadences (`Every ~14d`, `Monthly (~30d)`). Checks are scheduled ~6 hours *after* the expected upload window and automatically recalibrate as new chapters land (falling back to adaptive tiers if a scheduled story goes on hiatus).
- **Adaptive Tiers (Fallback & Staggered Dormant Sweep):** Stories without a detected schedule fall into four age-based tiers (`Hot`, `Warm`, `Cool`, `Dormant`), staggered on initial sync and ranked by normalized overdue ratio so active stories take priority without starving older dormant fics.
- **Automatic Cleanup:** Stories that flip to `Completed` remotely or return `StoryDoesNotExist` (`Deleted`) are permanently deactivated so they stop consuming daily check budget.

```toml
[library_poller]
enabled = true
library_sync_interval_hours = 6.0
tick_interval_seconds = 60.0

[library_poller.sites.fanfiction]
enabled = true
max_checks_per_day = 24
min_interval_minutes = 30.0
hot_max_age_days = 14
hot_interval_days = 1.5
warm_max_age_days = 90
warm_interval_days = 7.0
cool_max_age_days = 365
cool_interval_days = 21.0
dormant_interval_days = 60.0
# Optional overrides (leave empty to auto-detect from personal.ini / defaults.ini):
# include_tags = ["In-Progress"]
# exclude_tags = ["Completed", "Oneshot", "Abandoned"]
```

All `[library_poller]` settings are hot-reloadable and editable directly from the **Configuration → Library Poller** panel in the Web Dashboard.

## Anti-Bot & FlareSolverr

Many fanfiction archives (such as FanFiction.Net, Royal Road, and others) employ Cloudflare or custom anti-bot protections. AutomatedFanfic includes dedicated anti-bot subsystems to ensure reliable downloads:

- **FlareSolverr Integration**: Direct support for routing requests through a FlareSolverr proxy instance. Configurable per-site or globally in `personal.ini` via `use_flaresolverr_proxy`, `flaresolverr_proxy_address`, and `flaresolverr_proxy_port`.
- **Automatic Chromium Tab Crash Recovery**: When FlareSolverr's Chromium browser tab crashes (returning `HTTP 500: ... tab crashed`), AutomatedFanfic automatically detects the condition, destroys the dead FlareSolverr session via API, and provisions a clean session on retry.
- **Anubis Anti-Bot Challenge Handling**: Automatic detection and solving for Anubis challenge pages.
- **Royal Road Email Tracking Redirects**: Supports authenticated cookie forwarding for Royal Road `email-click.royalroad.com` tracking links.
- **One-Click Proxy Configuration**: The Web Dashboard's `personal.ini` visual editor features section bubbles with a one-click toggle to inject or remove FlareSolverr proxy directives for specific sites.

## Model Context Protocol (MCP)

AutomatedFanfic integrates a built-in [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server, enabling AI assistants (such as Google Antigravity, Claude Desktop, Cursor, and Cline) to monitor, diagnose, and control the download system directly.

The server provides 25+ specialized tools:
- **System Overview & Health**: `get_system_overview`, `test_calibre_connection`, `test_email_connection`, `test_antibot_status`
- **Queue & Lock Inspection**: `inspect_queues`, `inspect_coordinator_locks`, `inspect_cookiejar`
- **History & Diagnostics**: `get_story_diagnostics`, `get_story_history`, `query_download_history`, `query_retry_history`, `query_logs`
- **Live Controls & Interventions**: `inject_download`, `cancel_download`, `retry_now`, `retry_all_waiting`, `redownload_from_scratch`, `restart_daemon`, `toggle_site`, `get_poller_status`, `trigger_library_sync`

### Connecting an MCP Client

The MCP server supports two transport mechanisms:
1. **Stdio Transport**: Runs as a local CLI process via `python -m mcp_server` (ideal for local AI tools like Claude Desktop).
2. **Server-Sent Events (SSE) Transport**: Built directly into the FastAPI web server at `/api/mcp/sse` (ideal for remote Docker deployments).

For full client configuration examples and tool schemas, refer to the [MCP Setup & Integration Guide](docs/mcp-setup.md).
