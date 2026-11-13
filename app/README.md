# AgentOps War Room 后端

当前实现 PostgreSQL 版 Order / Payment，并接入 Prometheus 指标、Loki 日志、OpenTelemetry/Tempo 调用链及 Grafana。可复现延迟、服务不可用、受限业务连接池等待超时三类故障，按时间窗查询真实证据并验证恢复。

后端文档从 [学习入口](../docs/backend/README.md) 开始；第一次运行请读 [安装与首次启动](../docs/backend/study_guide/02_安装与首次启动.md)，读源码请看 [代码讲解目录](../docs/backend/codes_explain/README.md)，遇到异常请看 [故障排查手册](../docs/backend/runbooks/README.md)。

## Compose 启动（Windows PowerShell，Python 3.11+）

以下命令都在项目根目录 `myagent/` 执行，不是在 `app/` 中执行。若终端当前位于 `app/`，先运行 `Set-Location ..`。需要已安装并启动 Docker。已有 `venv` 可跳过创建。

```powershell
python -m venv venv
& ./venv/Scripts/python.exe -m pip install -r requirements-dev.txt
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
docker compose config --quiet
docker compose up --build -d
docker compose ps -a
```

应用端口只绑定本机：Order 8001、Payment 8002；数据库 5433。打开 [Order 接口文档](http://127.0.0.1:8001/docs)，或下单：

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8001/orders -ContentType 'application/json' -Headers @{'X-Request-ID'='my-first-order'} -Body '{"product_id":"book","quantity":2}'
```

预期 `PAID`、11800 分，响应头 `X-Trace-ID` 可用于 Tempo 查询。Grafana：http://127.0.0.1:3000；Prometheus：http://127.0.0.1:9090。`/metrics` 暴露指标，`/health` 检查进程响应，`/ready` 检查数据库与迁移。实验接口需要令牌。

## 故障与恢复

```powershell
& ./venv/Scripts/python.exe -m app.scripts.load --count 10 --concurrency 2
& ./venv/Scripts/python.exe -m app.scripts.lab delay --seconds 4
& ./venv/Scripts/python.exe -m app.scripts.load --count 4 --concurrency 2
& ./venv/Scripts/python.exe -m app.scripts.lab recover
& ./venv/Scripts/python.exe -m app.scripts.lab stop-payment
& ./venv/Scripts/python.exe -m app.scripts.lab recover
& ./venv/Scripts/python.exe -m app.scripts.lab pool --seconds 1
& ./venv/Scripts/python.exe -m app.scripts.load --count 8 --concurrency 8 --interval 0
& ./venv/Scripts/python.exe -m app.scripts.lab recover
```

日志与受限重置：

```powershell
& ./venv/Scripts/python.exe -m app.scripts.lab logs
# 以下清除本项目专用实验库的订单/支付，并恢复故障与商品价格。
& ./venv/Scripts/python.exe -m app.scripts.lab reset
```

停止完整环境用 `docker compose stop`，保留命名 Volume。下次用 `docker compose up -d` 继续运行，代码修改后加 `--build`。故障恢复验证后再按需要重置；重置不删除数据库或 Volume。

原有项目名、数据库名、Volume 名称和 Alembic revision ID 保持不变，因此已有数据库可以直接继续使用。`app/db/migrations/versions/` 中的两个文件是数据库升级链，不是旧后端备份，不应删除或重编号。

## 验证

```powershell
& ./venv/Scripts/python.exe -m unittest discover -s app/tests -v
# 真实验收连接已启动的监控栈，会注入并恢复三类故障，不清库。
& ./venv/Scripts/python.exe -m app.scripts.verify
```

34 项快速测试按接口、持久化、可观测性组织，使用一次性 SQLite 数据库，无需启动 Docker/PostgreSQL。覆盖参数校验、价格快照、支付结果与异常、防重、迁移、故障控制、指标、Trace 父子关系和证据查询边界。

统一真实验收会验证 PostgreSQL 并发防重、Order/Payment 重启后数据与防重行为、真实 Order → Payment → PostgreSQL 调用链、三个证据后端、三类故障及恢复。可用 `python -m app.scripts.verify --start` 先构建启动。报告写入 `artifacts/verification/`，压测报告写入 `artifacts/load/`。不要同时手工切故障或重置同一实验库。

预期答案保留在独立 `evaluation/` 目录，查询模块不读取它，也不复制进应用镜像。

## 当前目录

```text
app/
  order.py / payment.py       两个 HTTP 服务与应用工厂
  common.py / models.py       请求关联、日志、错误与接口数据结构
  settings.py                进程配置
  db/                        数据库连接、业务 SQL、表结构与升级链
  observability/             指标、Trace 与只读证据查询
  scenarios/                 三个可重复故障场景
  scripts/                   load、lab、reset_lab、query_evidence、verify
  tests/                     接口、持久化、可观测性测试及共享测试准备
compose.yaml                 完整业务与监控环境
observability/               监控组件配置和 Grafana 看板
```

支付超时仍记为 `PAYMENT_UNKNOWN`，没有自动对账或中断任务恢复；创建订单尚无幂等保护，勿因超时重复下单。Payment 防重只保护相同业务身份的记录，当前支付为模拟处理，不会真实扣款。
