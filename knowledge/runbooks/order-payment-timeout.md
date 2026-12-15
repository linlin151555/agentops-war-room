# Order 支付等待超时排查

版本：1.0
来源：app/order.py、app/settings.py、app/common.py

## 判断订单是否在等待支付时超时

适用于创建订单返回 HTTP 504、用户长时间等待订单结果，或者订单状态为 PAYMENT_UNKNOWN 的情况。

检查 Order 服务日志中的 payment_timeout 事件，记录 request_id、order_id 和 payment_id。核对接口返回的错误码是否为 PAYMENT_TIMEOUT。

Order 调用 Payment 时存在等待时间上限。实际等待上限由 PAYMENT_TIMEOUT_SECONDS 配置决定，默认值为 3 秒。

如果只有 HTTP 504，没有对应的业务错误码和日志，暂时不能确定超时发生在支付调用阶段。

## 区分支付超时和支付服务不可用

当 Order 返回 PAYMENT_TIMEOUT 时，表示等待支付结果超过时间上限。

当返回 PAYMENT_UNAVAILABLE 时，应检查 Payment 网络连接、服务健康情况和请求异常。

当返回 PAYMENT_DB_POOL_TIMEOUT 时，应优先检查 Payment 数据库连接池等待情况。

根据实际错误码选择排查方向，避免将所有订单失败归因于支付延迟。

## 支付结果未知时的处理原则

Order 等待超时后可能将订单标记为 PAYMENT_UNKNOWN，此时下游 Payment 仍可能继续执行。

使用原始 payment_id 查询支付状态，并结合 Payment 日志核对支付是否完成。

在缺少支付结果确认时，保留支付结果未知的判断，避免盲目重复下单或重复支付。