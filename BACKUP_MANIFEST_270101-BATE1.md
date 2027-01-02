# PolyHustle backup manifest

- Backup label: 270101多产品实盘BATE1版
- Source host: 43.161.254.224
- Domain: https://poly.hustle2026.xyz
- Source root: /home/ec2-user/polyhustle-hft
- Deployed frontend root: /var/www/polyhustle-hft
- Target branch: poly

## Included

- Backend and worker source under bot/, multiproduct/, server/, agents/, scripts/, tests/, docs/, research/, and root-level source files
- Frontend source under ui/src/
- Frontend build outputs under ui/dist/ and bot/ui/dist/
- Current deployed frontend files under deploy/webroot/polyhustle-hft/
- Nginx and systemd descriptors under deploy/nginx/ and deploy/systemd/
- Sanitized environment key template under deploy/env.example

## Excluded for safety

- .env values and private credentials
- .venv, dependency caches, node_modules
- SQLite databases, WAL/SHM files, logs, PID files, runtime locks, and Python caches
- Historical operational backup directories

Generated frontend dist directories are explicitly preserved.
