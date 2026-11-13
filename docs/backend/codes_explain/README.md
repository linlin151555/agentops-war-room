# 后端代码讲解：按一次请求的顺序读

不需要先掌握全部库。先理解“这一段接到什么、做了什么、交给谁”，再看写法。每篇都会用同一个例子：购买两本 book，服务端计算总额 11800 分。

## 阅读顺序

| 顺序 | 文章 | 解决的问题 |
| --- | --- | --- |
| 1 | [从一次下单认识代码](01_从一次下单认识代码.md) | 怎么从请求找到函数？陌生 Python 写法怎么读？ |
| 2 | [数据结构与配置](02_数据结构与配置.md) | 请求、响应、故障设置和环境变量是什么？ |
| 3 | [订单服务逐步阅读](03_订单服务逐步阅读.md) | 下单从哪里开始，什么时候保存，异常怎样处理？ |
| 4 | [支付服务与防重复](04_支付服务与防重复.md) | 支付怎样处理，为什么不会重复插入？ |
| 5 | [数据库与迁移](05_数据库与迁移.md) | 表、连接、事务和升级脚本如何配合？ |
| 6 | [公共请求处理与日志](06_公共请求处理与日志.md) | 每个请求如何得到编号、日志和统一错误？ |
| 7 | [指标与调用链](07_指标与调用链.md) | 数字和 Span 在代码哪里产生？ |
| 8 | [证据查询与命令行](08_证据查询与命令行.md) | 怎么用有限的参数查询真实证据？ |
| 9 | [压测故障与验收脚本](09_压测故障与验收脚本.md) | 人工操作怎样变成可重复的实验？ |
| 10 | [测试代码与完整覆盖](10_测试代码与完整覆盖.md) | 34 个测试各自保护什么？ |
| 11 | [容器与监控配置](11_容器与监控配置.md) | Python 以外的文件怎样把整套环境连起来？ |

## 每个源码文件在哪讲

| 文件或目录 | 主要讲解位置 |
| --- | --- |
| `app/models.py`、`app/settings.py` | 第 2 篇 |
| `app/order.py` | 第 3 篇 |
| `app/payment.py` | 第 4 篇 |
| `app/db/database.py`、`repositories.py`、`tables.py` | 第 5 篇 |
| `app/db/migrations/env.py`、`script.py.mako`、`versions/*.py`、`alembic.ini` | 第 5 篇 |
| `app/common.py` | 第 6 篇 |
| `app/observability/telemetry.py` | 第 7 篇 |
| `app/observability/queries.py`、`app/scripts/query_evidence.py` | 第 8 篇 |
| `app/scripts/load.py`、`lab.py`、`reset_lab.py`、`verify.py`、`app/scenarios/*.json` | 第 9 篇 |
| `app/tests/support.py`、`test_api.py`、`test_persistence.py`、`test_observability.py` | 第 10 篇 |
| `Dockerfile`、`compose.yaml`、依赖文件、`.env.example`、忽略文件、`observability/` | 第 11 篇 |
| `app/`、`db/`、`observability/`、`tests/` 中的 `__init__.py` | 第 1 篇：包说明，没有额外业务流程 |
| `app/README.md` | [后端运行入口](../../../app/README.md)，不是执行代码 |

章节编号只是阅读顺序，不是开发阶段。实际运行可先参考 [学习指南](../study_guide/README.md)。
