# Agent 命令说明

`modelledger-agent` 是给 AI Agent 和脚本使用的命令行接口：每条命令都把结果以 JSON 写到标准输出，便于程序解析。安装 ModelLedger 后即可在任意目录调用，无需为 Agent 配置 MCP 服务。使用 Git 后端的模型仓需要能从 `PATH` 找到 Git，以便在需要时从 Git 对象恢复快照。本地快照后端无需 Git，单层模型差异仍需要 Rhino 在线。

从源码运行时，用 `python -B src/modelledger_agent.py` 代替 `modelledger-agent`。

## 典型流程

工作台用户可以直接使用已有的项目路径。新项目先用 `project-init` 初始化，再到工作台的「模型」分区登记模型、保存版本。议题可以在登记模型之前创建。

```powershell
$project = './demo-project'

# 1. 初始化项目，创建议题
modelledger-agent --workspace $project project-init --name '立面演示'
modelledger-agent --workspace $project issue-create --title '核对立面调整' --body '检查二版开窗' --author '设计师A'

# 2. 查看项目上下文，找到模型 ID
modelledger-agent --workspace $project context --limit 10
$model = 'm_00000000000000000000000000000000'   # 换成 context 返回的实际 model_id
modelledger-agent --workspace $project model-versions $model

# 3. 让议题引用某个模型的两个版本和图层，再比较差异（差异比较需要 Rhino 在线）
modelledger-agent --workspace $project issue-reference 0001 --model-id $model --old-version v1 --new-version v2 --layer '立面'
modelledger-agent --workspace $project issue-diff 0001 --reference r1

# 4. 写审阅意见，查看议题
modelledger-agent --workspace $project issue-review 0001 --reference r1 --author '审阅人B' --body '窗洞位置已核查' --request-id 'facade-review-1'
modelledger-agent --workspace $project issue-show 0001
modelledger-agent --workspace $project issue-list --offset 0 --limit 10
```

## 命令一览

| 命令 | 作用 | 需要 Rhino |
| --- | --- | :---: |
| `project-init --name <名称>` | 初始化项目 | |
| `context` | 项目概况：模型、议题等 | |
| `model-versions <model_id>` | 列出某个模型的版本 | |
| `issue-create` | 新建议题 | |
| `issue-list` | 分页列出议题 | |
| `issue-show <编号>` | 查看议题详情 | |
| `issue-reference <编号>` | 让议题引用模型的一对版本（可选图层） | |
| `issue-review <编号>` | 对议题的某个引用写审阅意见 | |
| `issue-diff <编号>` | 比较引用中指定图层的差异 | ✓ |

每个命令都支持 `--help`。连接 Rhino 的端口可以在命令名前用 `--port` 指定，默认 `10500`。

## 返回格式

成功：

```json
{"ok": true, "result": { ... }}
```

失败：

```json
{"ok": false, "error": {"code": "invalid_reference", "message": "..."}}
```

| 情况 | 退出码 |
| --- | :---: |
| 成功 | 0 |
| 一般错误 | 1 |
| 参数解析错误 | 2 |

## 行为细节

**议题存储**
- 议题保存在项目内的 `.modelledger/issues.json`，写入时使用文件锁和原子替换。
- 已有项目第一次使用时从空议题列表开始；新议题的初始状态是 `open`。

**引用（`issue-reference`）**
- 每次调用追加一条引用，编号依次为 `r1`、`r2`……
- 引用绑定模型 ID、快照版本和 SHA-256；可以选择绑定图层（GUID、全路径或唯一名称）。
- `issue-diff` 和新的 `issue-review` 省略 `--reference` 时使用最新引用；已写的审阅保留原来的引用。
- 引用没有绑定图层时，可以在 `issue-diff` 时用 `--layer` 指定。

**差异（`issue-diff`）**
- 成功时状态为 `changed`、`no_difference` 或 `needs_reference`，结果中包含比较范围和限制。
- 版本、图层无效或快照损坏时返回 `invalid_reference`；Rhino 不在线时返回 `rhino_offline`。

**审阅（`issue-review`）**
- `--request-id` 在单个议题内去重：同一个键、同样内容，返回已保存的评论；同一个键、不同内容，返回 `request_conflict`。这让 Agent 重试时不会重复写入。
- `--author` 只用于本地记录，不做身份验证；访问权限由操作系统的文件权限控制。

**分页**
- 默认 `--offset 0`、`--limit 20`，最多 100 项。
- 页对象包含 `items`、`total` 和 `next_offset`；最后一页的 `next_offset` 为 `null`。
- 一条命令返回多个列表时，各列表分别分页。
