# PolyHustle backup manifest

- Backup label: 270101å¤šäº§å“å®žç›˜BATE1ç‰ˆ
- Source host: 43.161.254.224
- Domain: https://poly.hustle2026.xyz
- Source root: /home/ubuntu/polyhustle-hft
- Deployed frontend root: /var/www/polyhustle-hft
- Target branch: poly

## Included

- Backend and worker source under bot/, multiproduct/, server/, agents/, scripts/, tests/, docs/, research/, and root-level source files
- Frontend source under ui/src/
- Frontend build outputs under ui/dist/, bot/ui/dist/, and historical ops-backups/*/dist/
- Current deployed frontend files under deploy/webroot/polyhustle-hft/
- Nginx and systemd descriptors under deploy/nginx/ and deploy/systemd/
- Sanitized environment key template under deploy/env.example

## Excluded for safety

- .env values and private credentials
- .venv, dependency caches, node_modules
- SQLite databases, WAL/SHM files, logs, PID files, runtime locks, and Python caches
- Historical operational backup directories, with frontend dist directories retained explicitly

Generated frontend dist directories are explicitly preserved.

