# 数据库连接池竞争与慢请求排查

版本：1.0
来源：app/payment.py、app/order.py、app/observability/telemetry.py

## 识别数据库连接池等待超时

适用于并发请求增加后支付请求变慢、出现 HTTP 503，或者订单接口返回 PAYMENT_DB_POOL_TIMEOUT 的情况。

查询 Payment 的 db_pool_wait_timeout 日志，检查错误码 DB_POOL_TIMEOUT。

记录日志中的 pool_size、max_overflow 和 pool_timeout_seconds，结合相同时间窗口内的请求并发情况进行判断。

## 检查数据库连接占用

检查 Payment 服务的数据库连接池等待情况、数据库相关 Trace Span 和请求耗时变化。

在实验环境中可以查看 db.pool_hold Span，判断是否存在连接长时间占用的现象。

将连接池等待超时日志与慢请求的 request_id 对齐，同时核对故障时间窗口内的请求量和失败比例。

## 区分连接池压力与普通支付延迟

支付请求变慢可能来自数据库连接等待、支付处理延迟或其他下游调用。

如果存在 db_pool_wait_timeout 事件和匹配的请求错误，可以优先沿数据库连接池方向排查。

如果没有连接池等待记录，只有单次请求耗时较长，暂时不能确认连接池耗尽，应继续检查调用链和其他耗时阶段。