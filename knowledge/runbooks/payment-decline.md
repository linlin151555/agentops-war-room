# Payment 业务拒付排查

版本：1.0
来源：app/payment.py、app/order.py、app/models.py

## 判断支付是否被业务拒绝

适用于订单已经获得支付响应，但订单结果为 PAYMENT_FAILED 的情况。

查询 Payment 的 payment_completed 日志，检查 payment_status 是否为 FAILED，并使用 payment_id 核对支付记录。

同时检查 Order 的 order_completed 日志和 order_status，确认订单服务是否已经接收到明确的支付失败结果。

## 区分业务拒付与技术异常

业务拒付时，Payment 可以正常完成 HTTP 请求，同时在响应体中返回 FAILED 支付状态。

网络异常、支付等待超时、数据库连接池等待超时则可能导致 Order 无法确认支付结果，并将订单标记为 PAYMENT_UNKNOWN。

排查时同时检查 HTTP 状态码、业务状态、请求耗时和错误码，不能仅凭 HTTP 请求是否成功判断支付业务结果。

## 缺少支付记录时的停止条件

如果没有获得明确的支付失败记录，也没有 payment_completed 对应日志，应继续查询支付状态和关联请求。

如果只能观察到 Order 超时，暂时保留支付结果未知的结论。

尚未确认业务拒付前，不应直接将失败归因于拒付规则，也不应直接建议重复付款。