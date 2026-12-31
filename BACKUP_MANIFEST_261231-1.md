# PolyHustle backup manifest

- Backup label: `261231-1多产品实盘运行版`
- Source host: `43.160.244.149`
- Domain: `https://poly.hustle2026.xyz`
- Source root: `/home/ubuntu/polyhustle-hft`
- Deployed frontend root: `/var/www/polyhustle-hft`
- Target branch: `poly`

## Included

- Backend Python source under `bot/`, `multiproduct/btc5m/`, `server/`, `agents/`, `scripts/`, `tests/`, `docs/`, `research/`, and root-level source files
- Frontend source under `ui/src/`
- Frontend build outputs under `ui/dist/`, `ui/dist-replaced-20261012T040446Z/`, and `ui/dist.before-react-20261011-1805/`
- Deployed frontend assets and runtime UI scripts under `deploy/polyhustle-hft/`
- Nginx and systemd deployment descriptors under `deploy/nginx/` and `deploy/systemd/`

## Excluded for safety and repository hygiene

- `.env` files and private credentials
- Virtual environments and dependency caches
- SQLite databases, WAL/SHM files, logs, PID files, and runtime state
- Historical backup directories and operational snapshots
- Frontend `node_modules`

The deployed `ui/dist` directories were copied and force-added to Git even though the upstream ignore rules exclude generated build output.
