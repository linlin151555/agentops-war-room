# Payment 支付延迟排查

版本：1.0
来源：app/order.py、app/payment.py、app/common.py、agent/recovery/actions.py

## 识别支付延迟症状

适用于创建订单响应缓慢、Order 等待支付超时，或者支付结果在订单请求结束后才出现的情况。

检查 Payment 的请求耗时、支付开始事件、支付完成事件以及相同时间窗口内的 Order 错误日志。

如果只有服务整体延迟升高，需要继续核对具体订单请求，避免将其他操作的耗时误认为支付处理耗时。

## 核对同一次支付请求

在 Order 日志中查找 payment_timeout 事件，保留对应的 request_id。

在 Payment 日志中查找具有相同 request_id 的 request_completed 事件，确认 method 为 POST，path 为 /payments，并检查 duration_ms。

将 Payment 的实际处理耗时与 Order 的支付等待上限进行比较。同时核对两个服务的事件时间，判断 Payment 是否在 Order 超时之后才完成请求。

如果两个服务的 request_id 无法对应，先补充关联证据，暂时不要认定该慢请求导致了当前订单超时。

## 确认支付业务是否完成

根据 request_id 和 payment_id 查询 Payment 的 payment_started 与 payment_completed 日志。

检查 payment_completed 事件中的 payment_status，必要时通过支付查询接口核对最终业务状态。

request_completed 反映 HTTP 请求处理情况，单凭请求结束无法确定支付业务成功。还应核对支付状态以及请求所属的订单。