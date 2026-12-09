# 轮椅竞速场地的看板读数和播放配置的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`choose-announcement-output` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-scoreboard-program` | `edition`、`accepted` |
| 2 | `activate-scoreboard-program` | `edition`、`epoch` |
| 3 | `bind-display-controller` | `generation` |
| 4 | `ingest-scoreboard-frame` | `recorded` |
| 5 | `bind-display-controller` | `generation` |
| 6 | `ingest-scoreboard-frame` | `recorded` |
| 7 | `choose-announcement-output` | `selected`、`epoch` |
| 8 | `record-announcement-result` | `recorded`、`item` |
| 9 | `read-feedback-summary` | 业务成功 |
| 10 | `ingest-scoreboard-frame` | `recorded` |
| 11 | `choose-announcement-output` | `selected` |
| 12 | `bind-display-controller` | HTTP 409 |
| 13 | `read-decision-receipt` | 业务成功 |
| 14 | `sample-outcomes` | 业务成功 |

## 慢回执备播复核演示

`fixtures/backup-review.json` 演示一场三看板备播复核，用 `demo --scenario` 回放
（该文件是步骤数组，不是单个动作输入）：

```sh
python3 -m service --db state/backup.sqlite3 demo --scenario fixtures/backup-review.json
```

场景使用 `fixtures/backup-review.json` 中的步骤：开场为三块看板各预分配 100 条
探针，登记少量准时回执后在截止时刻裁决，并再次调用同一裁决入口验证返回的是同一份
冻结判断（`judged_now` 由 `true` 变为 `false`）。每块看板只有 1 条准时回执、99 条
仍在等待，因此均因 `below_quorum` 落选，备播看板为 `null`；等待中的探针没有被记成
已完成。完整的百条规模场景（甲 30/5 秒、乙 90/20 秒、丙 100/40 秒）见
`tests/test_backup.py`。
