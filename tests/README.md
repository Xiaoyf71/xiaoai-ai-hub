# 回归测试

五套测试，全部在作者的华为云服务器上对现网构建跑通过（wiring 29/29、media 46/46、notes 45/45、push 40/40、relay 89/89）。

| 文件 | 测什么 | 怎么跑 |
| --- | --- | --- |
| `notes_harness.py` | 记忆本纯逻辑（写入/查询/消歧/注入打分） | `python3 tests/notes_harness.py` |
| `push_harness.py` | 推送分类与发微信分支 | `python3 tests/push_harness.py` |
| `media_harness.py` | 媒体分类器、序号识别、清单问法 | `python3 tests/media_harness.py` |
| `test_relay.py` | relay.py 纯函数（pending/历史/EPG/探活） | `python3 tests/test_relay.py` |
| `wiring_harness.mjs` | 导入真实 config.js 跑跨轮状态迁移 | 在 migpt 容器内：`docker exec -e MIGPT_TEST=1 migpt node /app/wiring_harness.mjs` |

说明：

- 前三个 Python 套件默认读取部署路径 `/opt/migpt/config.js` 的 `PURE` 标记段；跑之前先把 `migpt/config.js` 放到该路径（见部署指南）。
- `wiring_harness.mjs` 需在容器内跑（它 `import` 真实的 `/app/config.js`）；测试路径用 `MIGPT_NOTES_PATH` 等环境变量重定向到 `/tmp`，不会碰生产数据。
- 夹具中的人名均为示例（阿明/小美），不含真实信息。
