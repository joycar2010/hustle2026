# polytest source backup

This backup captures the active `polytest.hustle2026.xyz` release on Tencent server `43.160.244.149`.

Included content is the backend source, frontend source and static assets, scripts, tests, deployment units from `/etc/systemd/system`, unit source copies, and the Nginx virtual host. The active release is `/home/ubuntu/poly261205/release`.

Runtime databases, heartbeat files, `.env`, credentials, caches, and virtual environments are excluded. `EXCLUDED.json` records the database filenames, sizes, and SHA-256 values for audit purposes.

The active release did not contain a `dist` directory. Its `web/` source and static assets are included without deletion. The separate `polyhustle-hft` application was kept out of this backup so the two domains remain independent.

No server files were deleted or modified during collection.
