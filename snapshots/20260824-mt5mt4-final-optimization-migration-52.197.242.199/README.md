# MT5/MT4 bridge migration snapshot: 20260824 final optimization migration

Source host: `52.197.242.199` (`EC2AMAZ-OFS2TK8`). Captured read-only on 2026-12-05 UTC.

Backup note: `20260824MT5MT4最终优化迁移对应桥程序备份`.

The snapshot preserves bridge source, EA source, deployment scripts, scheduled-task templates, Cell templates, release manifests, and rollback material from `C:\MT5Agent`, `D:\QHMT5`, `D:\QHCELL`, and `D:\MT4LAB`. Vendor terminals, generated history/cache, logs, virtual environments, compiled terminal binaries, and runtime databases are excluded from the public tree.

Sensitive `.env`, Cell environment, slots, account/position state, ledger SQLite files, and idempotency databases are encrypted in `../qh-mt5-sensitive-20261205.tar.gz.enc`. The local backup key remains outside GitHub.
