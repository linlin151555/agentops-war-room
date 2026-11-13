# Docker 操作命令速查

在包含 compose.yaml 的项目根目录执行。当前只有一份完整配置，不需要额外的监控覆盖文件。

| 目的 | 命令 |
| --- | --- |
| 检查配置，不输出展开后的密码等内容 | `docker compose config --quiet` |
| 首次启动或代码修改后更新 | `docker compose up --build -d` |
| 没改代码，继续运行 | `docker compose up -d` |
| 看所有状态，包含一次性迁移 | `docker compose ps -a` |
| 暂停全部服务，保留容器和 Volume | `docker compose stop` |
| 移除项目容器/默认网络，保留命名 Volume | `docker compose down` |
| 重启已有业务进程，不重新构建代码 | `docker compose restart payment order` |
| 看业务最后 100 行日志 | `docker compose logs --tail 100 order payment` |
| 持续跟踪业务日志，Ctrl+C 退出查看 | `docker compose logs -f --tail 100 order payment` |
| 看迁移失败原因 | `docker compose logs migrate` |
| 看监控采集和发送日志 | `docker compose logs --tail 100 alloy otel-collector` |
| 列出数据卷 | `docker volume ls` |
| 查看业务数据库卷信息 | `docker volume inspect agentops-week02-lab_week02_pgdata` |
| 查看当前数据库迁移编号 | `docker compose exec -T order python -m alembic current` |

`up` 是准备并启动，`--build` 是启动前构建，`-d` 是后台运行；`ps -a` 的 `-a` 让已退出任务也可见。migrate 的 `Exited (0)` 是正常完成。

`docker compose down -v` 会删除声明的命名 Volume，包括 PostgreSQL 和监控历史，不用于日常暂停。[Docker 官方说明](https://docs.docker.com/reference/cli/docker/compose/down/)

故障操作优先用 `python -m app.scripts.lab ...`，它固定项目并处理令牌；完整步骤见 [故障手册](runbooks/README.md)。命令背后的原理见 [首次启动](study_guide/02_安装与首次启动.md) 和 [配置讲解](codes_explain/11_容器与监控配置.md)。
