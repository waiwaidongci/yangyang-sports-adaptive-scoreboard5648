# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 慢回执备播动作

| 动作 | 作用 |
| --- | --- |
| `open-backup-review` | 开场，按看板预分配探针并登记截止时刻、等待上界和法定多数；可重放 |
| `record-backup-receipt` | 单条或批量登记回执，区分准时、晚到和等待中；可重放 |
| `adjudicate-backup-review` | 截止后裁决备播看板，同场重试只回传同一份冻结判断 |
| `read-backup-review` | 读取实时看板卡片、落选原因和已冻结判断 |
| `read-backup-receipts` | 按键集分页读取回执台账，支持按看板和探针定位 |

开场参数：`review`、`scope`、`opened_at`、`cutoff`（秒）、`boards`，可选
`probes_per_board`（默认 100）、`wait_budget`（默认 30 秒）、`quorum`（默认过半数）
和 `prior_review`（继承上一场晚到反馈，须同 scope）。裁决在 `at < cutoff` 时返回
409 `review_still_open`。回执三态为 `on_time`、`late`、`pending`，等待中和晚到都
不计入完成证据。300 次按键定位回执的读取保持在 2 秒以内。
