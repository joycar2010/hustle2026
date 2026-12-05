# MIX B 产品 mini 测试版

生产测试机：`Mixtest-server / 52.192.245.221`

本备份从服务器当前运行目录采集，备注为 `MIX B产品mini测试版`。

说明：当前 `origin/mix` 分支没有 `/opt/mix-lite` 的独立源码目录；本目录是从 `52.192.245.221` 运行现场建立的服务器现状归档，不会用仓库中的旧 Mix 应用覆盖测试机程序。

## 当前 MIX B mini

- `/opt/mix-lite`：Paper Shadow 后端、TradingAgents 适配器、MIX B 产品逻辑和内嵌前端 UI。
- 前端入口：`/opt/mix-lite/scripts/mix_lite_ui.html`。
- Python 后端源码：`/opt/mix-lite/scripts/*.py`、`/opt/mix-lite/src/`。
- 服务：`mix-lite.service`、`mix-lite-tradingagents.service`，采集时均为 `active/running`，`NRestarts=0`。
- Nginx：`test.hustle2026.xyz`，反代至 `127.0.0.1:8787`。

`mix-lite-source-ui.tar.gz` 保留了当前全部前端 UI 和后端源程序，共 59 个文件。当前 MIX B mini 没有独立 `dist/` 目录，前端由内嵌 HTML 提供；归档未删除或覆盖任何服务器文件。

## 兼容性归档

服务器上另有已停用的旧 `hustle-go.service`。为满足服务器程序完整留档，将其源代码、当前编译二进制和脱敏服务定义分别保存为：

- `legacy-hustle-go-source.tar.gz`
- `runtime/hustle-go`
- `config/systemd/hustle-go.service`

该旧 Go 服务不属于当前 MIX B mini 运行链路，服务采集状态为 `inactive/dead`，不得据此恢复或启动旧系统。

## 安全与恢复

- `manifest.json` 记录主机、服务、文件数量和 SHA-256。
- `SHA256SUMS.txt` 是本地备份文件清单；`SHA256SUMS.remote.txt` 是服务器采集时生成的原始校验清单。
- `SHA256SUMS.remote.txt` 是服务器采集时生成的原始校验清单。
- 已排除 API 密钥、密码、环境文件值、数据库、运行时状态、`var`、`__pycache__`、历史备份和旧二进制。
- systemd 文件中的敏感环境变量已替换为 `<REDACTED>`。
- 恢复前先校验 SHA-256，并解压到独立目录；不要覆盖正在运行的测试服务。

```sh
sha256sum mix-lite-source-ui.tar.gz legacy-hustle-go-source.tar.gz runtime/hustle-go
mkdir restore-mix-lite restore-legacy-go
tar -xzf mix-lite-source-ui.tar.gz -C restore-mix-lite
tar -xzf legacy-hustle-go-source.tar.gz -C restore-legacy-go
```
