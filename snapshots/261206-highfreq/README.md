# 261206高频流量优化版

Source: production host `35.74.138.6` (`/data/hustle2026`; `/home/ubuntu/hustle2026` is a symlink), plus `/data/hustle-go`. Capture date: 2026-12-06 Beijing time (2026-12-05 UTC). This is a new snapshot; previous branch trees and deployment files are preserved.

## Frontend deployment map

All paths below are relative to the snapshot's `frontend/` directory.

| Domain | Live document root |
| --- | --- |
| go.hustle2026.xyz | frontend-go/dist |
| admin.hustle2026.xyz | frontend-admin/dist |
| auto.hustle2026.xyz | frontend-auto/dist |
| www.hustle2026.xyz | frontend-app/dist |
| user.hustle2026.xyz | frontend-go/dist (shared) |
| app.hustle2026.xyz | frontend-app/dist (shared) |
| testgo.hustle2026.xyz | frontend-go/dist-testgo |
| testadmin.hustle2026.xyz | frontend-admin/dist (shared) |
| testauto.hustle2026.xyz | frontend-auto/dist (shared) |
| test.hustle2026.xyz | frontend-www/dist |

The four legacy/shared `frontend/dist*` directories are also preserved, including the shared `frontend/dist-go/sounds` alias. `frontend-app` is standalone static HTML/JS/image content and has no separate source directory on the host. The other frontend roots include their current source, public assets, build configs and dependency manifests. No node_modules, .env, or obsolete historical build copies were added.

The two frontend SHA-256 inventories were collected before and after the export; both inventories match. All 588 frontend files (including 288 files across ten current dist trees) matched their original byte hashes. The snapshot has Git text conversion disabled. No production files were deleted, overwritten, built or redeployed.

## Backend

`backend/backend` contains the current Python backend source, config, dependency manifest, scripts and tests. `backend/rust-engine` contains Rust source and Cargo manifests. `backend/hustle-go` contains Go source and module manifests from `/data/hustle-go` (not the running Python service). `backend/etc`, `backend/usr`, and `backend/db-structure` contain deployment configuration/scripts and database schema, not database contents.

Running services at capture: `hustle-python.service` and `hustle-rust-engine.service`. Three original ELF executables (Rust `cex-engine`, Go `hustle-go` and `server`) contain embedded credentials and are retained only in the separate local private backup, together with the original backend archive. Four backed-up source/config files had credential literals replaced with placeholders; production files were untouched. Restore deployment secrets from the controlled secret store and rebuild binaries from reviewed source. Runtime .env files, secret stores, live databases, logs, uploads, venv and build intermediate caches are excluded from the GitHub snapshot.

This snapshot is a source and deployment-artifact backup, not a full machine image or account-data backup.
