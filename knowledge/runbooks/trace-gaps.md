# Trace 缺失与跨服务补证

版本：1.0
来源：app/common.py、app/observability/queries.py、app/observability/telemetry.py

## 排查调用链缺失

适用于 Tempo 查询不到 Trace、调用链不完整、缺少 Payment Span 或无法根据 trace_id 还原请求的情况。

首先确认查询的服务名称、时间窗口和 trace_id 是否正确。检查追踪数据采集、导出和存储服务是否正常。

查询结果为空时需要区分没有匹配数据、尚未完成导出和查询服务不可用等情况。

## 使用日志关联跨服务请求

在缺少完整调用链时，优先从原始 HTTP 响应或 Order 日志中获得 request_id。

使用相同 request_id 查询 Order 和 Payment 日志，核对事件名称、时间、请求路径、状态码以及 duration_ms。

如果存在 trace_id，可以继续根据 trace_id 查询关联日志和调用链。只有 request_id 一致时，也应结合请求路径及业务编号确认关联关系。

## 保留观测缺口

如果只有 Order 一侧的日志，没有 Payment 请求记录或调用链，应明确记录下游证据缺失。

没有查到 Trace 无法证明请求未执行，也无法证明服务健康。

当日志、指标和调用链均不足以支持故障判断时，应保留证据不足的结论，并说明下一步需要补充哪些信号。