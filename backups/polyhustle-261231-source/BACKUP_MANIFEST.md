# PolyHustle 261231 多产品实盘调整版

- Source host: PolyHustle Tencent server 43.160.244.149
- Domain: https://poly.hustle2026.xyz
- Snapshot source: /home/ubuntu/polyhustle-hft
- Snapshot purpose: frontend and backend programs plus source files
- Created UTC: 2026-12-31 07:00:51Z
- Original archive SHA-256: 32a503ec209751caa0c91f3c05d429a9685252800f90b6bb29672412579c47c7

The snapshot preserves frontend build output directories. Runtime secrets, .env files, databases, virtual environments, node_modules, Python caches, PID files and logs were excluded from the Git backup.

## Sanitization

Two historical environment snapshots found inside the source archive were removed before committing because they contained live credentials. They were `backups/env.with-clob-creds-20261231` and `backups/live-chain-20261230T141824Z/env.snapshot`. The committed tree therefore differs from the original archive hash above.


## Preserved dist directories

- bot/ui/dist (473808 bytes)
- ops-backups/ui-pnl-singleline-20261009/dist (29742835 bytes)
- ui/dist (5573618 bytes)
- ui/dist-replaced-20261012T040446Z (5280552 bytes)

