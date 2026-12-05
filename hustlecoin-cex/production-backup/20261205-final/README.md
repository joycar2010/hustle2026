# Coin 20261205 最终备份保存版

本目录是 Coin 双服务器当前程序备份，备注：`20261205最终备份保存版`。

## 主机与域名

- Python 业务主机：`18.176.76.127`
- Rust 交易主机：`57.181.214.206`
- Coin 用户域名：`coin.hustle2026.xyz`
- Coin 管理域名：`coinadmin.hustle2026.xyz`

## 备份内容

- `python/python.tar.gz.part000`：Python 主机当前 `frontend`、`frontend-admin`、`python-business`、`deploy`，包含前端源代码、public 资源、生产 `static/spa`、`static/admin-spa` 和后端源程序。
- `rust/rust.tar.gz.part000`：Rust 主机当前 `rust-engine` 源代码、Cargo 文件、部署文件，以及正在运行的 `cex-engine` release 二进制。
- `python/meta`、`rust/meta`：Nginx/systemd 配置、服务状态、静态入口哈希和资源数量。
- `manifest.json`：主机、服务、归档、文件数量和逐文件 SHA-256 清单。
- `SHA256SUMS.txt`：本地备份文件清单。

当前采集时：`cex-business`、`cex-worker`、`cex-engine` 均为 `active/running`，`NRestarts=0`。前端入口哈希和 asset 数量记录在 Python meta 中。

## 排除范围

未复制凭证、环境变量文件、数据库、运行时行情/日志数据、Python 缓存、node_modules、Rust `target` 构建缓存、独立历史备份目录和 production-backup 目录。源代码目录中现存的 `.bak`/`.old`/`.prev` 文件作为源程序副本保留，因为本备份要求完整保存当前项目文件。

## 恢复

先校验归档 SHA-256，再解压到隔离目录；不要直接覆盖运行中的服务器：

```sh
sha256sum python/python.tar.gz.part000 rust/rust.tar.gz.part000
mkdir python-restore rust-restore
tar -xzf python/python.tar.gz.part000 -C python-restore
tar -xzf rust/rust.tar.gz.part000 -C rust-restore
```

本次为只读采集，没有重启服务、写入业务数据、修改配置或删除服务器文件。
