# UC External Integration Installer — Roadmap

The installer is evolving into a comprehensive management platform for Unfolded Circle external integrations. This roadmap focuses on reducing reliance on the official Web Configurator, improving deployment reliability, and extending management and diagnostic capabilities.

All items below are proposals, not claims of completed implementation. Existing functionality should be retained and extended where applicable. Priorities are indicative rather than release commitments.

## 1. Installation and deployment

- [x] **Unified installation wizard** — Combine installation, version selection, container configuration, Remote registration and native integration setup into a single guided process. Allow users to skip individual steps.
- [ ] **Installation compatibility checks** — Validate CPU architecture, Docker image availability, build requirements, local package dependencies, available disk space and port conflicts before installation.
- [ ] **Duplicate integration instances** — Clone an existing integration with selectable options for copying configuration, environment variables, version selection and update policies. Allocate a unique driver ID and port.
- [ ] **Custom build profiles** — Save per-integration Dockerfile overrides, build arguments, source paths, runtime commands, volume mappings and platform selections. Make profiles reusable across installations and updates.

## 2. Remote and integration management

- [x] **Remote registration matrix** — Add a dedicated page showing which integrations are registered, configured and connected on each Remote. Support registering, configuring, reconnecting and unregistering directly from the matrix. Distinguish connected, setup required, error and unregistered states.
- [x] **Entity explorer** — Browse all entities provided by an integration on a selected Remote, including entity IDs, states, attributes, supported features and commands. Include command testing with appropriate confirmation for consequential actions.
- [x] **Integration dependency analysis** — Before unregistering or removing an integration, check whether its entities are used in activities, macros, Home pages, profiles or button mappings, where exposed by the Core API.
- [x] **Integration Web UI access** — Detect or manually configure additional HTTP ports exposed by integrations. Add an Open Web UI action for integrations with their own management interface, with optional isolated embedding where supported.
- [ ] **Registration repair** — Detect incorrect driver URLs, version mismatches, orphaned registrations and disconnected drivers. Provide individual repair actions without unnecessarily deleting configured instances.

### Registration matrix concept

| Integration | Remote 3 | Remote 2 | Virtual Remote |
| --- | --- | --- | --- |
| VIDAA TV | Connected | Unregistered | Connected |
| Apple TV | Connected | Connected | Setup required |
| Denon AVR | Connected | Connected | Unregistered |
| Stream View | Setup required | Unregistered | Connected |
| PS5 Connect | Connected | Error | Unregistered |

*Illustrative states only; not live registration data.*

## 3. Updates and rollback

- [ ] **Update history and rollback** — Maintain previous deployment versions, image digests, source commits and configuration snapshots. Display the active deployment, retained previous images and archived deployments, with rollback actions where available.
- [x] **Transactional updates** — Extend existing container replacement rollback to include persistent configuration snapshots, application-level startup verification and Remote connectivity validation.
- [x] **Release notes** — Display GitHub release notes directly in the Updates tab, including breaking changes, links to commits and published release dates.
- [x] **Update all** — Select multiple updates, review target versions and run them sequentially or with configurable concurrency. Allow stopping the batch when an update fails.
- [ ] **Custom update channels** — In addition to stable and pre-release channels, allow tracking Git branches, commit SHAs and custom Docker image tags.
- [ ] **Update exclusions** — Skip a particular release, postpone updates until a specified date or temporarily suspend automatic updates.

## 4. Monitoring and diagnostics

- [x] **Historical resource monitoring** — Store CPU, RAM, network I/O, uptime, restart count and health history per integration. Present historical metrics in charts, such as a 24-hour memory usage comparison across integrations.
- [x] **Automatic recovery policies** — Configure recovery actions for unhealthy containers, failed Integration API handshakes or repeated Remote connection failures. Include retry limits, exponential backoff and crash-loop protection.
- [x] **Integration connection diagnostics** — Diagnose individual communication layers instead of relying exclusively on Docker container status:
  1. Docker container state
  2. TCP listener reachability
  3. Integration WebSocket handshake
  4. Remote registration
  5. Remote driver connection
- [ ] **Support bundle generator** — Generate a downloadable ZIP containing relevant logs, runtime information, container metadata, version details and registration diagnostics, with credentials and sensitive configuration automatically redacted.

## 5. Container management

- [x] **Configuration file editor** — Browse and edit files in an integration's persistent configuration directory with validation and backups.
- [x] **Resource limits** — Configure CPU limits, memory limits and restart policies.
- [x] **Network settings** — Support host networking, bridge networking and configurable port mappings where compatible.
- [x] **Volume management** — Add persistent directories and read-only mounts.
- [x] **Device passthrough** — Configure USB devices, serial adapters and hardware acceleration devices.
- [x] **Container inspection** — Display Docker metadata, image layers, mounts, environment variables and runtime arguments.
- [x] **Storage management** — Show image, source repository, configuration and backup disk usage per integration.
- [x] **Private repositories** — Support authenticated GitHub repositories with securely stored, scoped credentials.

## 6. Backup and portability

- [x] **Scheduled backups** — Automatic backups with retention policies.
- [x] **Selective restoration** — Restore individual integrations or settings without replacing the entire installer.
- [x] **Configuration snapshots** — Automatically create snapshots before updates and configuration changes.
- [x] **Backup destinations** — Support local directories, SFTP, WebDAV and S3-compatible storage.
- [x] **Deployment manifest** — Export integration definitions, versions, ports, update policies and registrations into a portable configuration file.
- [x] **Disaster recovery** — Recreate an entire installer deployment on another host from an encrypted backup.

## 7. Interface improvements

- [ ] **Structured navigation** — Group the growing feature set into dedicated sections without overcrowding the Installed page.
- [ ] **Global search** — Find integrations and relevant management views from a common search interface.
- [ ] **Integration tags and groups** — Organize installed integrations into user-defined categories.
- [ ] **Customizable columns** — Allow users to select the information shown in list views.
- [ ] **Compact display density** — Provide a more compact layout for managing many integrations.
- [ ] **Keyboard command palette** — Provide keyboard-driven access to navigation and management actions.
- [ ] **Custom instance names and icons** — Personalize integration instance presentation.
- [ ] **Saved filtering presets** — Save and reuse common filter combinations.

### Proposed navigation

| Integrations | Remotes | Monitoring | System |
| --- | --- | --- | --- |
| Installed | Remotes | Health | Backups |
| Browse | Registration matrix | Metrics | Settings |
| Updates | | Logs | |
| Entities | | Activity | |
| | | Operations | |

## 8. Backend and architecture improvements

- [x] **Modularize `uc_installer.py`** — Separate registry, Docker, Remote API, setup, updates and backup services.
- [ ] **SQLite persistence** — Introduce transactional state storage for deployment history, metrics and operation history.
- [ ] **Server-Sent Events (SSE)** — Push dashboard changes, job progress and connection states instead of relying on frequent polling.
- [ ] **Persistent job queue** — Recover queued operations after installer restarts.
- [ ] **Per-instance operation locks** — Prevent conflicting rebuild, update, setup and lifecycle operations.
- [x] **Automated CI testing** — Catch missing functions, broken API endpoints and frontend regressions before deployment.
- [ ] **Browser integration tests** — Test installation, registration, configuration and updates end to end using mocked Remotes.
- [ ] **Security hardening** — Improve secret storage, session authentication, CSRF protection and audit logging.

## Recommended implementation priorities

| Priority | Feature | Status |
| --- | --- | --- |
| P0 | Backend modularization and automated regression testing | Implemented |
| P0 | Transactional updates and configuration rollback | Implemented |
| P0 | Real integration connectivity diagnostics | Implemented |
| P1 | Unified installation wizard | Implemented |
| P1 | Remote registration matrix | Implemented |
| P1 | Entity explorer and dependency analysis | Implemented |
| P1 | Integration Web UI access | Implemented |
| P1 | Release notes and Update all | Implemented |
| P2 | Historical monitoring and automatic recovery | Implemented |
| P2 | Scheduled backups and disaster recovery | Implemented |
| P2 | Advanced container configuration | Implemented |
| P3 | Deployment templates | Planned |

### P0 verification

- Backend services are separated into `installer_services/`; the main file
  retains API wiring, shared application state and orchestration.
- Regression CI covers real service imports, API routes, protocol traffic,
  transactional failures, persistent configuration restoration and recovery.
- Docker-backed smoke coverage exercises a candidate that listens successfully
  but fails the UC protocol and must be rolled back.
- Physical Remote validation remains a deployment acceptance check. Mocked
  Core API tests do not imply that every driver or firmware has been tested
  on hardware.
- Automatic rollback is implemented. Retained image/version history and manual
  historical image rollback remain separate planned features; P2 retains data
  snapshots and adds scheduled encrypted backups.

### P1 verification

- Registry, additional-instance, custom-repository and archive installation flows
  share the guided deployment, optional Remote registration and native setup workflow.
- Registration matrix, entity explorer, dependency review, Web UI settings and
  release/batch management use authenticated backend APIs.
- The matrix includes non-destructive reconnect and URL repair; broader orphaned
  registration management remains a separate planned feature.
- Dependency analysis is bounded by the configuration exposed by the Core API.
  Unavailable sections are explicitly reported.
- Batch execution is sequential with stop-on-error and safe cancellation of queued
  members. Persistent job queues remain planned.
- Automated service/API regressions and a Chromium smoke workflow cover the P1
  functionality against mocked Core API responses. Physical Remote and
  driver-specific Web UI validation remain deployment acceptance checks.

### P2 verification

- Historical metrics and recovery policies use private SQLite storage with
  bounded history, persisted suspension and crash-loop protection. Broader
  SQLite migration of deployment and operation history remains planned.
- Runtime changes are journaled and preserve the exact installed image. Bridge
  networking, resource limits, managed mounts and explicit device passthrough
  are validated; actual driver/hardware compatibility is host-specific.
- Configuration file edits and retained pre-deployment snapshots support
  selective restoration without silently changing image/version.
- Portable encrypted archives include exact images and deployment data;
  fresh-host restore preserves destination access settings and leaves physical
  Remote registrations for explicit review/repair.
- Local retention and optional SFTP, WebDAV and S3-compatible copies are
  supported. Remote destination lifecycle/retention is configured separately.
- Regression tests cover persistence, validation, encryption, safe import,
  scoped credentials and authenticated APIs. Chromium tests exercise the
  management workflows; Docker acceptance coverage includes bridge-mode
  replacement and portable backup/restore. Real off-host destination
  credentials, physical Remotes and device passthrough remain deployment
  acceptance checks.

Other proposed items remain in scope even when not individually assigned a priority.

## Project naming

- [ ] **Consider renaming the project to UC External Integration Manager** — Installation is increasingly only one capability of the application, rather than its primary purpose. The rename is a proposal, not an approved change.

