![](docs/screenshots/logo.png)

# UC External Integration Installer

A self-hosted web application for installing, configuring, updating, monitoring, and managing **Unfolded Circle external integrations**.

The installer provides a browser-based interface for managing integration instances, registering drivers on UC remotes, viewing logs and health data, maintaining Docker resources, and updating the installer itself.

![Installed Integrations](docs/screenshots/installed-integrations.png)


## Quick Navigation

- [Features](#features)
- [Registry](#registry)
- [Installation](#installation)
- [Updating](#updating)
- [Uninstalling](#uninstalling)
- [Web interface](#web-interface)
- [Notifications](#notifications)
- [Integration installation](#integration-installation)
- [Configuration](#configuration)
- [Security](#security)
- [Project structure](#project-structure)
- [REST API](#rest-api)
- [License](#license)

---

## Features

- Browse and search the external integration registry
- Install integrations directly from public Git repositories outside the registry
- Install from prebuilt container images or build from source
- Run supported official Unfolded Circle integrations externally in Docker
- Run multiple instances of the same integration
- Start, stop, restart, rebuild, configure, and remove integrations
- Select integration versions and configure update policies
- Register and unregister drivers on multiple UC remotes
- Detect remote availability before registration
- View live container statistics and integration health
- View installer and integration logs with search, filters, time ranges, and live follow
- Monitor host, Docker, remote, and installer health
- View support diagnostics
- Track active, completed, and failed operations
- Configure webhook notifications
- Back up and restore installer state
- Reconcile managed containers and prune Docker build data
- Update the installer from stable releases or optional development builds
- Responsive desktop and mobile interface
- Optional bearer-token authentication

## Registry

This project uses [Jack Powell's `uc-intg-list` repository](https://github.com/JackJPowell/uc-intg-list) as its default source for the external integration catalog.

Default registry URL:

```text
https://raw.githubusercontent.com/JackJPowell/uc-intg-list/refs/heads/main/registry.json
```

The registry, its entries, and their metadata are maintained separately from this project.

The registry source can be changed in **Settings** or with the `UC_REGISTRY_URL` environment variable.


## Installation

```bash
curl -fsSL https://raw.githubusercontent.com/jstnjx/uc-external-integration-installer/main/install.sh | sudo bash
```

After installation, open:

```text
http://<host-ip>:8900
```

Complete the first-time setup wizard. When releases are available, the newest stable release is selected as the default installer update source.

## Updating

The installer can update itself from the web interface.

Stable GitHub releases are shown by default. Development branches and individual branch commits can be enabled with **Settings → Updates → Dev builds**.

The updater can install:

- Stable release tags
- The latest commit from an enabled branch
- An individual commit from an enabled branch

The currently installed release, branch, or commit is shown in the header and preselected in the update page.

You can also rerun the installer:

```bash
curl -fsSL https://raw.githubusercontent.com/jstnjx/uc-external-integration-installer/main/install.sh | sudo bash
```

Installed integration containers and configuration are preserved.

## Uninstalling

```bash
curl -fsSL https://raw.githubusercontent.com/jstnjx/uc-external-integration-installer/main/uninstall.sh | sudo CONFIRM=1 bash
```

Unregister drivers from your UC remotes before uninstalling if you do not want registrations left behind.

## Web interface

### Installed

The default page for operating installed integration instances.

![Installed Integrations](docs/screenshots/installed-integrations.png)

- Runtime state and resource usage
- Lifecycle controls
- Version management
- Update policies
- Remote registration
- Bulk actions
- Configuration
- Logs
- Backup and restore
- Rebuild and removal

![Integration Update Settings](docs/screenshots/integration-updates.png)

### Browse

Browse and install supported entries from the configured registry.

![Browse Integrations](docs/screenshots/browse-integrations.png)

### Remotes

Manage UC remotes and their drivers.

![Remotes](docs/screenshots/remotes.png)

- Add and edit remotes
- Test reachability
- View bundled, external, and custom drivers
- Register and unregister integrations
- Detect unavailable remotes before registration

Remote credentials are stored in the installer data directory. Keep that directory private.

### Logs

View installer-service or integration-container logs.

![Logs](docs/screenshots/logs.png)

- Live follow
- Text and regular-expression search
- Severity filters
- Time-range filters
- Saved log views
- Error navigation
- Copy and download

### Activity

View recorded installer events such as installs, updates, registrations, removals, settings changes, and maintenance operations.

![Activity](docs/screenshots/activity.png)

### Health

![Health](docs/screenshots/health.png)

Displays:

- Host CPU, memory, disk, load, and uptime
- Statistics for installer-managed Docker containers
- UC remote reachability and latency
- Installer process, registry, job, and error statistics

### Settings

![Settings](docs/screenshots/settings.png)

Configure:

- Integration port range
- Registry source
- Stable and development update sources
- Installer service settings
- Health probing
- API authentication
- Notifications
- Backup and restore
- Settings export and import
- Docker reconciliation and pruning
- Runtime diagnostics

### Configure an integration on a Remote

In **Installed**, open an integration's details and choose **Configure integration**.
Select a Remote where the external driver is already registered. The installer
loads the driver's setup schema from the Remote Core API and guides you through
initial setup or reconfiguration, including dynamic input and confirmation
pages. The Remote's saved PIN or API key is used only by the installer backend.
Closing the dialog stops polling and lease renewal; use **Abort setup** if you
want to cancel the Remote session explicitly. An existing active session can
be resumed when the dialog is reopened.

**Container settings** remains a separate action for changing environment
variables and the listening port. Configuration through the native setup flow
does not rebuild the container.

The native setup UI supports text, password, multiline text, number, checkbox,
dropdown and information fields, plus raster confirmation images. Driver
Markdown is displayed as plain text; unsupported fields or images may require
the Remote web configurator. Keep-alive is used when the Remote advertises a
session lease.

### Guided integration installation

The registry installation form, additional-instance form, custom GitHub repository
form and release archive upload lead into one guided installation workflow:

1. Select the version and optional port/environment variables; leave defaults to skip customization.
2. Review the installation and optionally select one or more configured Remotes.
3. Deploy the container and follow its actual installation job.
4. Register the driver on each selected Remote, or skip that Remote.
5. Open native setup and complete any required pairing or configuration; skip if desired.
6. Review installation, registration and configuration outcomes.

Closing the wizard during a deployment does not cancel the underlying transaction.
The operation remains visible in Operations. Failed or uncertain registration and
setup results are not reported as successful.

### Registration matrix

Open the **Registrations** tab to see each installed instance against every
configured Remote. The matrix uses backend-owned Remote snapshots; unavailable
or stale Remotes are reported as unknown, not as unregistered.

Actions include register, configure, reconnect, inspect entities, repair a URL,
refresh driver metadata and unregister. Reconnect requests target enabled
integration instances. URL repair uses the Core API PATCH endpoint and verifies
that the registration has not changed since review; it never deletes and
re-registers a driver. A non-external driver with a conflicting identifier is
not modified.

### Entity explorer and dependency analysis

Open **Entities** or choose **Entities** from an integration's management
actions. Select a Remote and installed instance to browse configured entities
and additional available entities. Inspect identifiers, types, features,
states and attributes, and search or filter by configuration status.

For configured entities the command list is retrieved via the Core WebSocket
`get_entity_commands` request, with command metadata from
`/api/cfg/entity/commands`. Testing a command requires explicit confirmation
and JSON parameters; the backend verifies entity ownership and command support
again immediately before submitting it. The installer does not guess commands
from the entity type. If the Remote firmware does not expose entity-specific
commands or authentication is unavailable, command execution is disabled.

**Dependency analysis** checks the entity IDs of the selected integration
against activities (included entities, sequences, button mappings and UI),
macros, remote-entity mappings/UI, profile/Home pages and groups where exposed
by the Core API. Unavailable sections are flagged as incomplete rather than
claimed to be clear. References embedded inside opaque custom scripts or
undocumented structures cannot be guaranteed to be found.

All removal and unregistration actions require dependency review and explicit
confirmation when invoked from the UI, including bulk removal. The backend
rejects destructive requests with references or incomplete scans unless the
caller explicitly acknowledges dependencies using the
`acknowledge_dependencies=true` query parameter. Removing an installer-managed
container does not automatically unregister its drivers.

### Integration Web UI

Open **Installed → Integration details → Management → Web UI settings**.
Configure a port, protocol and path or an explicit HTTP(S) URL. The detector
checks HTTP endpoints on listening sockets owned by the selected container's
processes; it does not scan unrelated host services. Detected endpoints are
candidates, not a guarantee of a management UI. Non-loopback-only listeners,
paths other than the root, and environments without readable Linux procfs may
require manual configuration.

**Open Web UI** opens the saved address in a new tab by default. Optional
isolated embedding uses a sandbox without same-origin privileges, does not
forward installer credentials, and always offers an external link. Browser
frame restrictions, authentication/storage requirements and HTTPS mixed-content
policies can make an embedded interface unavailable.

### Release notes and batch updates

The **Updates** tab supports exact-tag GitHub release notes with published dates,
pre-release labels, highlighted potential breaking changes, release links and
commit comparison links. Missing release notes are reported honestly; plain Git
tags may not have an associated release description. Notes are rendered as text
to avoid executing untrusted repository markup.

Select updates individually, select all, or clear the selection. **Update all /
Update selected** opens a target-version review with a stop-on-error option.
The backend validates the reviewed target versions and reserves the selected
instances, then executes them sequentially through transactional deployments.
A batch displays queued, running, successful, failed and skipped outcomes.
**Stop after current update** lets the in-progress transaction finish or roll
back safely and skips remaining members. Batch state is retained during the
installer process lifetime; persistent queue recovery after a process crash is
a separate roadmap item.

### Historical monitoring and automatic recovery

Open **Metrics** to compare installed instances over 1 hour, 6 hours, 24 hours,
7 days or 30 days. The backend stores one sample per minute in a private SQLite
database, retains 30 days of history, and aggregates long ranges for charting.
CPU utilization, memory usage, cumulative received/sent network bytes, uptime,
Docker restart count and health/container state are recorded. Network counters
are unavailable for some host-network containers; gaps are not replaced with
zero. Shared image and source storage sizes are not additive.

Under **Installed → Integration details → Management → Recovery policy**, opt
into automatic recovery for an individual integration. Configure actions for
container failures, Integration API failures and matching Remote driver
connection errors, along with consecutive failure threshold, retry window,
maximum attempts, and initial/maximum exponential backoff. Recovery checks
run independently of browser sessions. The retry budget, manual-stop
suspension and crash-loop latch survive installer restarts. A manually stopped
integration is not automatically started; explicit Start/Restart resumes the
policy. Docker's own configured restart policy is independent. A latched
policy requires an explicit budget reset. Unknown/offline Remotes, idle
connections and authentication-required responses are not treated as verified
failures. Recovery does not delete Remote registrations.

### Advanced container management

**Advanced runtime** configures CPU cores, memory (MiB), Docker restart policy,
host/bridge networking, additional TCP/UDP published ports, managed persistent
volumes (including read-only mounts), and explicit character/block device
passthrough from `/dev`. Host networking remains the default. Bridge mode
publishes the driver's main TCP port; drivers that require multicast discovery
or host networking may need to stay in host mode. Port claims, mount targets,
device paths and resource limits are validated. Settings survive updates and
rebuilds, and advanced changes reuse the exact installed image through the
transactional deployment coordinator. Stopped containers remain stopped.

**Configuration files** browses regular files in the instance configuration
directory. UTF-8 files up to 1 MiB can be edited with JSON/YAML/TOML syntax
validation and optimistic-concurrency checks. Directory/file symlinks are
not followed. Each edit saves a private previous version (up to 50 per
instance) and applies through a rollback-capable deployment. Syntax validation
does not guarantee driver-specific configuration semantics.

**Config snapshots** retains five previous persistent configuration/runtime
archives per instance, automatically captured from the stopped-container
snapshot before replacement. Select configuration and/or runtime sections
to restore without changing the installed image/version. Snapshots can contain
secrets, so they are stored privately and unencrypted downloads require care.
Full historical image/version rollback remains a separate roadmap feature.

**Inspect container** exposes image ID, layer digests, mounts, runtime options,
published ports, resource limits and restart policy. Environment values and
runtime commands are hidden until explicitly revealed. **Storage usage** shows
per-instance image/source/configuration/runtime/snapshot sizes and overall
backup/monitoring disk usage.

**Private repositories** is available from Backups. Add a fine-grained GitHub
token with read-only Contents access for a specific GitHub repository. The
token is stored in a mode-0600 file, not embedded in repository URLs, Docker
build arguments or returned by the API. Git's credential helper only supplies
it to the exact HTTPS repository; the same scoped credential is used for its
GitHub REST metadata requests. This does not automatically grant access to
other private submodules or package registries.

### Scheduled encrypted backups and disaster recovery

Open **Backups → Schedule** to enable periodic backups (1–720 hours) with a
local retention count of 1–100 archives, or **Create backup** to run one
manually. A backup includes exact Docker image exports, integration records,
source trees, configuration and persistent runtime data, Remote definitions
and credentials, installer settings, repository credentials, backup destination
settings and recovery policy definitions. Monitoring and operation history,
prior backup archives and the scheduled-backup passphrase are not included.

Images are exported before graceful container shutdown. Running containers
are then briefly stopped to capture consistent persistent files and returned
to their original running or paused state afterward. Stopped containers stay
stopped. A persistent recovery record lets the installer resume interrupted
backup shutdowns after a restart. Pending backup/import recovery blocks
conflicting operations. Backups need substantial temporary free disk space
for image exports and compressed data.

The `.ucbackup` file format uses AES-256-GCM authenticated encryption and a
scrypt-derived key with a random salt and nonce. A minimum 12-character
passphrase is required. The entire encrypted archive is authenticated before
any extraction or deployment mutation. For unattended scheduled backups the
passphrase must be stored in a private local file; keep a copy separately
and protect the installer host. Unencrypted working data is confined to
private directories and removed after successful completion or startup recovery.

**Destination** optionally copies the completed encrypted archive to an
existing local directory, password-authenticated SFTP (pinned SSH host key),
HTTPS WebDAV, or S3-compatible object storage. TLS certificate verification
is enabled; credentials are not returned by the UI. Local retention does not
delete off-host copies; configure their lifecycle on the destination. If an
off-host copy fails, the local encrypted backup is retained and the operation
reports the copy failure. Live credentials and network access to a destination
must be tested in the deployment environment.

**Browse** an existing archive or use **Browse backup file** to upload an
encrypted archive for read-only inspection. Enter its passphrase to authenticate
the entire archive, then navigate folders, filter entries, preview UTF-8 text
(up to 1 MiB) and download individual regular files (up to 32 MiB).
JSON previews are formatted without altering the backup. Links and special
files are never followed; nothing is extracted, restored or applied to Docker.
Unlocked sessions expire after 15 minutes or when closed; at most two may be
open at once. Decrypted data uses an anonymous temporary file, automatically
released even if the Linux installer process exits. Use HTTPS or a trusted
local connection; previews and downloaded files may contain secrets.
Large archives may require significant temporary free space and indexing time.

**Restore to this host** is intentionally limited to an empty installer with
no managed containers or existing persistent files. On a replacement host,
install the installer with Docker, open Backups, select the encrypted archive
and enter its passphrase. The backend authenticates and validates the archive,
loads exact image IDs, imports data through a recoverable filesystem journal,
and recreates containers according to their saved state. A failed container
recreation leaves the imported configuration intact and can be retried from
Backups. New-host device paths, ports, architecture and network discovery may
need adjustment. The destination's access token and service unit are preserved;
Remote advertise IP overrides are cleared so they can be recalculated. Remote
registrations on physical devices are not overwritten automatically: review
and repair them from the Registration matrix. Scheduled backups require
explicit re-enabling with a passphrase.

**Export manifest** produces a redacted JSON inventory of integrations, exact
image/version information, runtime settings, update policy and known Remote
registrations. Secret environment values are deliberately omitted. The legacy
unencrypted backup and settings export/import workflows remain available for
selective portability; use encrypted disaster backups for full recovery.

### Transactional integration deployments

Installation, rebuilds, version changes, automatic updates and container
reconfiguration now use the same journaled deployment coordinator.

1. Capture live matching Remote registrations and determine whether any setup
   session is running. Defer replacement if a known registered Remote cannot
   be reached.
2. Stop the previous container without deleting it. Snapshot both its
   configuration and persistent runtime data directories, preserving file modes,
   ownership and symbolic links.
3. Start the replacement with the same instance and driver identity.
4. Verify stable Docker startup, the TCP listener, Docker HEALTHCHECK when
   configured, and the Unfolded Circle Integration API authentication/version
   exchange over WebSocket.
5. Check matching Remote registrations and previously active driver connections.
   Update registration URLs only with PATCH, not unregister/re-register.
6. Commit installed metadata and remove the old container only after verification.

On failure, the installer removes the candidate, restores the exact previous
container by Docker ID, restores persistent files and installed state, and
reverts changed Remote registration URLs. A private journal in
`<data-dir>/deployment-journal/` supports recovery after an installer restart.
Recovery is attempted at startup; if it cannot complete, the dashboard displays
a recovery notice. Select the affected integration and use **Retry deployment
recovery**. Conflicting operations and maintenance are blocked until recovery.

Snapshots are temporary rollback data, not a retained deployment history or
scheduled backup. Large persistent data directories require sufficient free disk
space. Backups and archive imports require a security-patched Python version
with `tarfile.data_filter`.

### Connection diagnostics

Open **Installed → Integration details → Management → Connection diagnostics**.
The live check displays Docker state, TCP reachability, the WebSocket protocol
probe, and registration plus driver connection state for each configured Remote.
Idle/standby, setup required, unknown, authentication required and disconnected
states are distinguished from verified active connections.

The installer does not read Remote-stored integration authentication tokens.
A driver that requests authentication is reported as such, rather than marked
as verified. A previously active Remote can confirm authenticated connectivity;
a header-authenticated replacement without an active Remote is refused because
it cannot be validated. Remotes not known to be registered that are offline
cannot be checked; they are reported as unknown, not as successful checks.

## Notifications

Webhook notifications can be enabled per event category.

Supported formats include:

- Discord webhooks
- ntfy
- Slack-compatible or generic JSON webhooks

Notifications include event type, host, timestamp, integration name, instance ID, and other relevant context where available.

## Integration installation

Each integration runs as an installer-managed Docker container using host networking.

The installer attempts installation in this order:

1. Pull a prebuilt GHCR image
2. Build with the repository's Dockerfile
3. Use a built-in language-specific builder
4. Fall back to Nixpacks when available

### Installing outside the registry

The **Browse** page includes **Install from repository** for integrations that are
not listed in the configured registry. Enter a public HTTP(S) Git repository URL
or GitHub `owner/repository` shorthand. The installer clones the source and uses
the same Dockerfile, language detection, and Nixpacks build pipeline as registry
installs.

Optional repository settings include:

- Git tag, branch, or commit SHA
- Source subdirectory for monorepos
- Explicit Dockerfile path
- Explicit Python entrypoint
- Optional WebSocket endpoint path such as `/ws`
- Integration name, internal integration ID, and driver ID
- Port and environment variables

When `driver.json` is present, the integration name and driver ID are detected
automatically. Custom repository metadata is stored with the installed instance,
so rebuilds, version changes, additional instances, registration, backups, and
restores do not depend on a registry entry. Repository code runs with the same
access as any other integration container; only install repositories you trust.
Credential-bearing repository URLs are rejected and private-repository
authentication is not stored by the installer.


### External WebSocket endpoints

Most Python integrations accept WebSocket connections at the root URL. Some
integrations expose a dedicated endpoint instead. The Home Assistant integration,
for example, listens at `/ws`; the installer now includes this path automatically
when registering it with a Remote. Custom repository installs can set the same
value with the **WebSocket path** advanced option. Existing Remote registrations
with an outdated URL must be reviewed in the Registration matrix. **Repair URL** patches the existing external driver without deleting its configured entities.

Managed containers have mDNS publishing disabled by default because the installer
registers them directly through the Remote Core API. This prevents duplicate mDNS
service-name races during rebuilds while leaving explicit Remote registration as
the single source of truth.

Persistent configuration is stored below:

```text
/var/lib/uc-external-integration-installer/config/
```

The data directory can be changed with `UC_INSTALLER_DATA`.

## Configuration

Most configuration is available in the web interface.

Environment variables provide installation-time defaults:

| Variable | Default | Description |
| --- | --- | --- |
| `UC_INSTALLER_HOST` | `0.0.0.0` | Web UI bind address |
| `UC_INSTALLER_PORT` | `8900` | Web UI port |
| `UC_INSTALLER_DATA` | `/var/lib/uc-external-integration-installer` | State, configuration, backups, and source data |
| `UC_INSTALLER_TOKEN` | empty | Optional bearer token |
| `UC_PORT_START` | `8000` | First automatically assigned integration port |
| `UC_REGISTRY_URL` | `uc-intg-list` registry | Integration registry URL |
| `UC_INSTALLER_UPDATE_REPO` | this repository | Installer update repository |
| `UC_INSTALLER_UPDATE_BRANCH` | `main` | Branch fallback when no release is available |
| `UC_INSTALLER_SERVICE` | `uc-external-integration-installer` | systemd service name |
| `UC_INSTALLER_ALERT_WEBHOOK` | empty | Default webhook URL |
| `UC_INSTALLER_HEALTH_PROBE` | `1` | Set to `0` to disable passive container listener checks |

## Security

The installer controls Docker and should be treated as a privileged administration service.

- Enable an access token on shared networks
- Do not expose port `8900` directly to the public internet
- Use a reverse proxy with HTTPS for remote access
- Protect the installer data directory because it can contain remote credentials and integration secrets

## Development and regression tests

The FastAPI application remains in `uc_installer.py`; backend services live in
`installer_services/` and can be tested independently. Registry and version
lookup, Docker runtime preparation, Remote API transport, native integration
setup, backup/restore, live connectivity and journaled deployment are separated
from API routing and worker orchestration.

Run the regression suite without startup workers, Docker or a physical Remote:

```bash
python -m pip install -r requirements.txt ruff
UC_INSTALLER_DISABLE_BACKGROUND=1 python -m unittest discover -s tests -v
ruff check --select F821 uc_installer.py dashboard_cache.py installer_services tests
for file in static/*.js; do node --check "$file"; done
```

GitHub Actions runs Python 3.11 and 3.13 tests, undefined-name checks, OpenAPI
generation, frontend syntax checks, Chromium browser smoke tests for the P1 and P2 workflows, and an isolated Docker-backed replacement
and rollback smoke test. The loopback WebSocket tests exchange real UC protocol
messages; Remote API behavior is tested with mocks.

## Project structure

```text
uc-external-integration-installer/
├── uc_installer.py
├── install.sh
├── uninstall.sh
├── requirements.txt
├── dashboard_cache.py
├── installer_services/
│   ├── registry.py
│   ├── updates.py
│   ├── docker_runtime.py
│   ├── remote.py
│   ├── setup.py
│   ├── backup.py
│   ├── connectivity.py
│   ├── deployment.py
│   ├── entities.py
│   ├── management.py
│   ├── batch.py
│   ├── monitoring.py
│   ├── advanced.py
│   ├── disaster.py
│   ├── backup_destinations.py
│   ├── snapshots.py
│   └── repository_auth.py
├── tests/                    # service, API, protocol and Docker regression tests
├── static/
│   ├── index.html
│   ├── styles.css
│   ├── api.js
│   ├── app.js
│   ├── navigation.js
│   ├── dialogs.js
│   ├── installed.js
│   ├── remotes.js
│   ├── logs.js
│   ├── settings.js
│   ├── operations.js
│   ├── enhancements.js
│   ├── health.js
│   └── favicon.svg
├── LICENSE
└── README.md
```

## REST API

The web interface uses the same REST API that is available for automation.

When authentication is enabled:

```http
Authorization: Bearer <token>
```

Interactive OpenAPI documentation is available at:

```text
http://<host-ip>:8900/docs
```

### Health and diagnostics

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/api/health` | Basic service health |
| `GET` | `/api/health/overview` | Host, Docker, remote, and installer health |
| `GET` | `/api/diagnostics` | Support diagnostics |
| `GET` | `/api/stats` | Managed-container runtime statistics |
| `GET` | `/api/instances/{id}/connectivity` | Live Docker, TCP, Integration API and Remote checks |
| `GET` | `/api/deployments/recovery` | List interrupted deployments requiring recovery |
| `POST` | `/api/instances/{id}/deployment-recovery` | Queue recovery of an interrupted deployment |

### Setup and settings

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/api/setup` | First-run and runtime setup data |
| `GET` | `/api/settings` | Read general settings |
| `PUT` | `/api/settings` | Update general settings |
| `GET` | `/api/settings/alerts` | Read notification settings |
| `PUT` | `/api/settings/alerts` | Update notification settings |
| `POST` | `/api/settings/alerts/test` | Send a test notification |
| `GET` | `/api/settings/export` | Export settings without secrets |
| `POST` | `/api/settings/import` | Import settings |

### Registry and versions

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/api/registry` | Read the integration registry |
| `GET` | `/api/updates` | Check installed integration updates |
| `GET` | `/api/integrations/{id}/versions` | List available integration versions |

### Monitoring, advanced runtime and disaster recovery (P2)

| Method | Endpoint | Description |
| --- | --- | --- |
| GET | `/api/metrics/history?hours=24&ids=...` | Historical resource and health samples |
| GET / PUT | `/api/instances/{id}/recovery-policy` | Persistent automatic recovery policy and retry state |
| GET / PUT | `/api/instances/{id}/advanced-runtime` | Validated transactional Docker runtime settings |
| GET | `/api/instances/{id}/config-files` | List editable configuration files |
| GET / PUT | `/api/instances/{id}/config-file` | Read or transactionally edit a text file with an etag |
| GET | `/api/instances/{id}/config-file-history` | Retained previous file versions |
| GET | `/api/instances/{id}/snapshots` | Retained pre-deployment snapshots |
| POST | `/api/instances/{id}/snapshots/{filename}/restore` | Selectively restore configuration/runtime data |
| GET | `/api/instances/{id}/container-inspection` | Docker image, runtime and redacted environment metadata |
| GET | `/api/storage` | Per-instance and host storage usage |
| GET / PUT | `/api/repository-credentials` | Manage scoped private GitHub credentials |
| GET | `/api/backups` | Encrypted backup inventory, schedule and restore status |
| PUT | `/api/backups/schedule` | Configure backup schedule and local retention |
| PUT | `/api/backups/destination` | Configure optional off-host copies |
| POST | `/api/backups/create` | Queue an encrypted portable backup |
| POST | `/api/backups/{filename}/download-ticket` | Request single-use encrypted archive download |
| POST | `/api/backups/restore` | Authenticate and import a portable archive on an empty host |
| POST | `/api/backups/recreate/{id}` | Retry a missing recovered container |
| POST | `/api/backups/recover` | Resume an interrupted backup/import recovery |
| GET | `/api/deployment-manifest` | Export redacted deployment inventory |

### Integration management (P1)

| Method | Endpoint | Description |
| --- | --- | --- |
| GET | `/api/registration-matrix` | Backend snapshot of per-Remote registrations and driver states |
| POST | `/api/remotes/{rid}/instances/{id}/reconnect` | Reconnect or explicitly repair a matching external registration |
| GET | `/api/remotes/{rid}/instances/{id}/entities` | Configured and available entities |
| GET | `/api/remotes/{rid}/instances/{id}/entities/{entity_id}/commands` | Entity-specific command definitions |
| PUT | `/api/remotes/{rid}/instances/{id}/entities/{entity_id}/command` | Test a confirmed, supported command |
| GET | `/api/instances/{id}/dependencies` | Analyze entity references across Remotes (optional `remote_id`) |
| GET | `/api/remotes/{rid}/drivers/{driver_id}/dependencies` | Analyze references for a specific Remote driver |
| GET / PUT | `/api/instances/{id}/web-ui` | Read or save Web UI settings |
| GET | `/api/instances/{id}/web-ui/discover` | Detect container-owned HTTP endpoints |
| GET | `/api/instances/{id}/release-notes?tag=...` | Retrieve exact-tag release metadata |
| GET / POST | `/api/update-batches` | List or start sequential update batches |
| GET | `/api/update-batches/{batch_id}` | Read batch progress and member outcomes |
| POST | `/api/update-batches/{batch_id}/stop` | Stop queued updates after the current member finishes |

### Installed integrations

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/api/installed` | List installed instances |
| `POST` | `/api/integrations/{id}/install` | Install a registry integration |
| `POST` | `/api/custom-integrations/install` | Install directly from a public Git repository |
| `POST` | `/api/integrations/{id}/add-instance` | Add another instance |
| `POST` | `/api/integrations/{id}/config` | Configure the default instance |
| `POST` | `/api/integrations/{id}/{start\|stop\|restart}` | Control the default instance |
| `DELETE` | `/api/integrations/{id}` | Remove the default instance |
| `POST` | `/api/instances/{id}/{start\|stop\|restart}` | Control an instance |
| `POST` | `/api/instances/{id}/config` | Reconfigure an instance |
| `POST` | `/api/instances/{id}/rebuild` | Rebuild an instance |
| `POST` | `/api/instances/{id}/auto-update` | Update the instance update policy |
| `DELETE` | `/api/instances/{id}` | Remove an instance |
| `POST` | `/api/install-archive` | Install a supported release archive |

### Logs and operations

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/api/installer/logs` | Read installer logs |
| `GET` | `/api/installer/logs/stream` | Stream installer logs |
| `GET` | `/api/instances/{id}/logs` | Read integration logs |
| `GET` | `/api/instances/{id}/logs/stream` | Stream integration logs |
| `GET` | `/api/events` | Read activity history |
| `GET` | `/api/jobs/{job_id}` | Read an asynchronous job |
| `GET` | `/api/operations` | Read persisted operation history |

### Remotes and drivers

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/api/remotes` | List remotes |
| `POST` | `/api/remotes` | Add a remote |
| `PUT` | `/api/remotes/{id}` | Update a remote |
| `DELETE` | `/api/remotes/{id}` | Remove a remote |
| `POST` | `/api/remotes/{id}/test` | Test remote connectivity |
| `GET` | `/api/remotes/{id}/drivers` | List remote drivers |
| `POST` | `/api/remotes/{id}/register/preflight` | Validate a registration |
| `POST` | `/api/remotes/{id}/register` | Register an integration |
| `DELETE` | `/api/remotes/{id}/drivers/{driver_id}` | Unregister a driver |
| `GET` | `/api/registrations` | Read registration state |

### Backup and maintenance

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/api/backup` | Download a backup |
| `POST` | `/api/restore` | Restore a backup |
| `POST` | `/api/maintenance/reconcile` | Reconcile managed containers and state |
| `POST` | `/api/maintenance/prune` | Prune selected Docker data |

### Installer updates

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/api/update/status` | Read installed and available update state |
| `GET` | `/api/update/builds` | List releases, branches, and branch commits |
| `POST` | `/api/update/apply` | Install a selected release, branch, or commit |
| `POST` | `/api/update/restart` | Restart the installer service |

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE).



## Extended integration management

The Installed instance details expose duplication, reusable build profiles, deployment history and rollback, update controls, custom names/icons, tags/groups and diagnostic support bundles. The installation wizard includes compatibility preflight; checks that cannot establish build compatibility are identified as warnings or unknown, not guaranteed compatibility.

- Duplicate creates independent instance identity and port. Copying persistent configuration is available for stopped source instances; review copied device identity/credentials. Rebuildable source is required.
- Build profiles support relative source/Dockerfile paths, build arguments (not credentials), runtime command arrays, managed mounts and platform override.
- Update channels can track release policy, a GitHub branch, exact commit SHA or Docker image tag. Custom targets resolve to commit SHA/image registry digest. Skip versions, postpone until a timestamp or suspend automatic updates separately.
- Deployment history retains exact images with the five latest snapshots; rollback replaces historical config/runtime data and keeps the current port. Older archived rows are informational. Back up important state before rollback.
- Registration repair distinguishes mismatches and unmatched external registrations; an unmatched registration may belong to another host. Removal is explicit, dependency-aware and guarded by the registration identity.
- Use Ctrl/Cmd+K for global search/commands. Installed list filters, column visibility and density are stored per browser; instance labels/icons/tags/groups are backend settings.

Operations and deployment history persist in SQLite. Queued install/rebuild/reconfigure recipes and unstarted update-batch members recover across restart. In-flight operations are not blindly replayed; journal recovery handles interrupted replacement. SSE carries cached dashboard and job changes, with polling fallback.

### Credential storage and sessions

Credential metadata (settings, Remote credentials, alerts, scoped repository credentials and backup destinations/schedules) migrates from plaintext JSON to authenticated encryption using a host-local private `credentials.key`. Keep the key with protected metadata if copying the data directory directly; use encrypted portable backup/export for migration to another host. Losing the key prevents decryption. This is not protection against root access or a compromised installer host. Integration runtime configurations, environment values and rollback snapshots may contain secrets and remain permission-restricted. The browser exchanges the configured master token for an expiring, revocable session bearer kept in session storage; master-token API clients still work. Cross-origin API mutations are rejected and mutation routes/status are audited without request bodies or authentication headers. Review optional logs in support bundles before sharing.
