# Backup manifest

- Source host: `43.198.229.151`
- Domain: `https://poly.hustle2026.xyz`
- Snapshot scope: current frontend programs and source, backend programs and source, current deployment service and nginx configuration
- Requested label: `270103BTC-ETH-多产品实盘PAPER修复版`
- Frontend build assets retained: `ui/dist`, `ui/dist-replaced-20261012T040446Z`, `ui/dist.before-react-20261011-1805`, `bot/ui/dist`
- Deployment files retained under `deploy/systemd` and `deploy/nginx`
- Runtime databases and market state were excluded from the Git backup
- Secret environment files and credentials were excluded from the Git backup
- Python caches and log files were excluded from the Git backup
- Remote archive SHA-256: `81cea09c6e9bed27db24e8f78aeb4d81f65a6e1cfbdb35ac3e0276db416526d8`
