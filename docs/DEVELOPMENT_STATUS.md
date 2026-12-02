# Development branch feature status

This branch is a development preview. No production Remote migration or Docker integration testing has been performed. Test on a spare Remote/host, preserve a backup, and review the dry-run plan before making changes.

## Included
- Unified list/grid details, grouping/tags, renaming, runtime resource limits, environment profiles, instance cloning and Web UI port links.
- Management dashboard, update overview, changelogs, update policies/exclusions, activity-aware automatic updates, staged sibling updates, persistent pre-replacement rollback snapshots and version history.
- Remote registration matrix, non-destructive external URL repair, unmanaged registration detection, configured/available entity management and dependency scanning.
- Sample-based metrics/history, centralized log search, port and storage reporting, scheduled local backups/retention.
- Native-to-external migration preview, isolated source-built target, entity mapping, full Remote backup, staged writes, read-back verification and recovery journal. Source is retained.
- Catalog displays available compatibility metadata.

## Remaining work / limitations
- Physical Remote and Docker end-to-end testing, older firmware compatibility, driver-specific command compatibility and opaque integration-owned data.
- Multi-host agents, remote-to-remote migration, automatic Remote discovery.
- Encrypted/offsite backups and complete host migration.
- Stronger protocol health/recovery, startup dependencies, adoption of arbitrary Docker containers, local-directory/registry-image installation, schema-based dynamic configuration.
- Enforced compatibility policies, registry-side verified manifests, ratings, health/artifact cache/opt-in telemetry. These require registry backend coordination.
- Dependency scan covers documented readable configuration; unsupported references are blockers/warnings, not silently rewritten.
