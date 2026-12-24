# Agent 命令说明

`modelledger-agent` 是给 AI Agent 和脚本使用的命令行接口：每条命令都把结果以 JSON 写到标准输出，便于程序解析。安装 ModelLedger 后即可在任意目录调用，无需为 Agent 配置 MCP 服务。使用 Git 后端的模型仓需要能从 `PATH` 找到 Git，以便在需要时从 Git 对象恢复快照。本地快照后端无需 Git，单层模型差异仍需要 Rhino 在线。

从源码运行时，用 `python -B src/modelledger_agent.py` 代替 `modelledger-agent`。

## 检查点与正式提交

同一模型继续编辑时，向 Rhino MCP 的 `ledger_status` 传入上次核对的版本号，例如 `{"since":"v3.2"}`。若返回 `display_only=true` 且 `review_required=false`，该版本到当前 `head` 之间只有图层显隐或排序变化，直接沿用已有模型判断，无需逐层查询差异。纯显示编辑的成功回执也会给出这两个标记和空的 `layers`。混合修改、隐藏对象、疑似备份或证据不足时按原流程核对。

免查只覆盖已确认的检查点区间或本次编辑。仍需确认活动文档、目标对象、签出和未保存修改。CLI 的 `context` 在有纯显示尾段时给出起点 `display_only_since` 和次数 `display_saves`，如果上次核对的版本更早，仍须检查之前的变化。

Agent 备份默认使用检查点。只有用户明确要求提交正式版本时，Agent 才能调用 record 或提交操作。工作文件要先保存到磁盘，接管模式下的 Rhino 实时编辑则由恢复组捕获。Agent 编辑后尚未存盘时，checkpoint 与 record 会拒绝读取较旧的磁盘文件，先在 Rhino 中保存再重试。手动保存监听与接管开关彼此独立。

```powershell
modelledger-agent --workspace $project checkpoint $model --owner Agent --request-id run-01 --message '调整入口前' --session study --draft '入口方案调整'
modelledger-repo --repo $repo checkpoint $file --owner Agent --request-id run-02 --message '比较前'
```

工作台 POST `/api/ws/model/checkpoint` 需要 ws、model_id、owner、request_id、message，可传 session 和 draft。相同内容复用当前位置，响应中的 version 为实际节点，草稿供提交时编辑。重试沿用原请求 ID 和原说明。使用 model-versions 查看 kind、parent_id 和 head_version。已清理的节点仍有记录，不能恢复快照。工作台 POST `/api/ws/model/history` 接受 ws、rel_path 和 action，支持 settings、switch、promote、edit、preview 和 clean。切换使用 version 指定目标，提交检查点另传 message。设置用 enabled 控制手动保存监听，days 控制已收录检查点的保留天数。

## Rhino 自动恢复点

在工作台右上角点击 **Rhino 连接状态**（离线时显示“离线预览模式”），打开 **由 ModelLedger 接管 Agent 编辑**。默认关闭，离线也能设置。同一系统用户下，所有接入 ModelLedger MCP 的工作空间从下一次写入开始使用新设置，无需重启。关闭后不再生成新恢复点，已开始的编辑照常结算，已有副本和版本保留，签出保护继续生效。遇到未处理的中断或存档失败，仍需按下方说明处理。

开关保存在用户应用数据目录的 `ModelLedger/rhino-auto-record.json`（Windows 默认位于 `%LOCALAPPDATA%` 下）。如设置了 `MODELLEDGER_STATE_DIR`，工作台与 MCP 进程须使用同一目录。开关不会修改 Agent 的连接配置。

先在工作台登记模型，在 Rhino 中打开对应工作文件并启动 MCP。把每个客户端的 Rhino stdio 服务指向 `modelledger-rhino-mcp`，每个服务绑定一个工作空间和一个本机端口。以下是安装后的配置示例，请替换工作空间绝对路径、监听端口和客户端标签。

```json
{
  "mcpServers": {
    "rhino": {
      "command": "modelledger-rhino-mcp",
      "args": ["--workspace", "C:/demo/project", "--port", "10500", "--owner", "client-A"]
    }
  }
}
```

源码运行时，命令用 `python`，在参数最前面加 `"-B", "C:/demo/ModelLedger/src/rhino_mcp.py"`。每个 stdio 进程生成一个会话 ID。请为不同 Agent 启动独立进程。共享一个长驻进程会合并会话。`--owner` 是配置者提供的标签，默认“未知”，没有身份认证。入口直接连接 Rhino HTTP 插件，不支持 Router 的多实例 slot 管理。原有网关、直接访问插件、手工操作及脚本另写其他文件均可绕过保护。

### 接入官方 Router

需要保留多实例时，把原有 Rhino stdio 启动命令改成 `modelledger-rhino-router --owner 客户端标签`，也可从源码运行 `python -B src/rhino_router.py --owner 客户端标签`。默认使用 Windows 用户目录下的官方 Router，其他位置用 `--router` 指定其可执行文件。保留已有 Rhino 环境变量。每个客户端独立启动，工作台无需常开。切换后重新连接 MCP，用 `list_slots` 和 `ledger_status` 核对 slot、文档、enabled、registered 和 head。最后一组记录属于整个工作空间，注意核对其中的 doc。没有这两个工具时检查旧连接或缓存。

Router 模式按当前文档向上寻找工作空间，要求有多个实例时明确指定 slot。接管开启后，每次有可识别变化的写调用立即建立检查点，包括官方 open_doc 的导入。保存、关闭文档及关闭实例先留恢复点。自动检查点不写回工作文件。多个客户端配置相同 owner 时靠会话 ID 区分，标签不代表认证身份。每次潜在写入需要完整快照，耗时和磁盘占用随模型增大，前后捕获仍有开销，连续编辑可复用上次检查点。

请用版本库保留历史，正常显隐与建模分开调用。Router 在执行前检查常见隐藏备份或隐藏与创建混用的脚本。执行后如隐藏对象增加会返回 more_hidden，涉及多个变化图层或疑似历史层会同时报告错误。此时编辑可能已执行并建立检查点，请核对现场，不能盲目重试。规则基于文本和快照差异，可能误报或漏报，不自动删除对象。手动操作、直连插件、外部脚本和脚本内自行保存不受完整约束。

### 检查点说明

两种入口都给会改模型的工具（`run_python`、`run_csharp`、`run_command`、`open_doc`、`set_layer_material` 等）加了必填参数 `ledger_note`，内容直接作为检查点说明，不转发给 Rhino。读取、保存、关闭和 Grasshopper 画布工具不加。

- 写“对象：动作与结果”，简明扼要，30 字以内，例如“P09 酒店：屋顶改为两级退台”。不写图层路径、编号、工具名，不写“修改模型”这类空话。超过 80 字会截断。
- 漏填不拦截编辑，说明记为“未填说明：P09_酒店与商业等 2 处，14 个图层”。编辑前的检查点记为“编辑前自动存档”。工具报错时末尾加“（执行报错）”。
- 会话、工具名和完整图层清单保存在恢复组记录中，用 `ledger_status` 查询。

更新后需重新连接 MCP，客户端才会看到新参数。

### 单端口模式何时产生检查点

- 查询和截图直接转发。脚本、命令等潜在写入在执行前后各写一个完整 3dm，按对象几何与属性、图层、块定义、材质等表、文档字符串及部分单位和容差判断变化。纯视图、部分插件私有数据和未纳入比较的设置可能不触发新检查点。无变化时可复用原检查点。
- 恢复点的新指纹计算失败时，用同一份副本按图层全路径计算旧指纹。该组统一用旧指纹结算，组记录的 `layer_index_error` 保存降级原因。两套指纹都无法生成时，待结算的编辑仍需人工确认恢复点。
- 同工作空间的写调用串行执行。未登记或工作空间外的模型返回 `unmanaged`。有活动签出、基线写入失败或发现内部存档时阻止受管原件编辑。自动快照不保存原件，显式保存命令和用户脚本仍可修改原文件。
- 默认空闲 90 秒后结算，约每两秒检查一次。`--idle 0` 逐次结算。调用 `ledger_finish`、正常关闭输入、切换作者或文档也会结算。外部编辑在下一次写入前被发现时分组，不能区分调用期间混入的人工编辑。打开、关闭、保存文档会先结算并保留离开前的副本，返回 `boundary`。

### 查找恢复点和处理失败

写工具返回的最后一个文本块包含 `modelledger`。用 `ledger_status` 查询当前组，传 `id` 可查历史组。组记录包含请求 ID、操作者、文档身份、写入前后的检查点 ID、变化图层和结算结果。可按 ID 在版本树核对，重要检查点请钉住。旧组和中断现场可能仍有独立文件。

- `edit=error` 表示工具报告失败，部分修改仍可能已建立检查点。以 `status` 和 `version` 核对。进程异常退出后，新进程可用 `ledger_finish` 结算遗留的 `pending` 组。
- `archive_failed` 时先排查签出和版本冲突，再用 `ledger_finish` 重试原副本。版本头变化会阻止覆盖。重复提交使用同一组 ID，重试无需重新运行脚本。
- `interrupted` 表示执行结果或事后副本不确定。确认脚本已停止、当前文档及内容正确后，向 `ledger_finish` 传 `{"confirm":"组ID"}` 重新捕获。无法重新捕获或需要人工合并时，核对后传 `{"park":"组ID"}` 搁置失败组，保留副本并停止自动提交。相同进程内重复的写请求 ID 会被拒绝。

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
| `issue-list [--all]` | 分页列出议题 | |
| `issue-projects` | 列出工作区内各项目及跨项目议题的总数、未关闭数 | |
| `issue-show <编号>` | 查看议题详情 | |
| `issue-reference <编号>` | 让议题引用模型的一对版本（可选图层） | |
| `issue-review <编号>` | 对议题的某个引用写审阅意见 | |
| `issue-diff <编号>` | 比较引用中指定图层的差异 | ✓ |
| `issue-workflow <操作> <编号>` | 运行原生复审、意见状态、方案、决定、实施、验收和归档等操作 | |
| `issue-import-legacy` | 导入旧版 JSON 议题并返回编号映射 | |

每个命令都支持 `--help`。连接 Rhino 的端口可以在命令名前用 `--port` 指定，默认 `10500`。

### 工作台版本接口

`model-versions` 继续返回分页的版本记录。工作台详情 `GET /api/ws/model/detail` 中的受管模型版本只附带预览地址、缓存统计和 `has_layer_index`。如需指定版本的缓存图层清单，调用 `GET /api/ws/model/version-layers`，传入 `ws`、`model_id`、`version`，响应包含版本、SHA-256 和图层。没有图层数据时 `layers` 为 `null`。

`GET /api/ws/model/layer-changes` 接受 `ws`、`model_id`、`old`、`new`，比较两个已存版本。响应的 `source` 为 `index` 或 `cache`，并返回图层状态和分类后的共享资源状态。旧缓存证据不足时，相应状态为 `unverified`。议题引用的 `issue-diff` 仍通过 Rhino 执行单层对象差异。

工作台用 `GET /api/ws/model/layer-index-plan` 获取缺失版本及预估秒数。确认补建后，以 `ws`、`model_id`、`version` 调用 `POST /api/ws/model/layer-index`。生成索引需要 Rhino 在线，已有有效索引时直接返回。正常存版时，指纹或索引写入失败会跳过索引，版本和预览照常保存。新版本的缓存文件以 `layer_index_error` 记录原因。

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
- `--workspace <工作区路径>` 默认选择 `issues/_工作区/`。`-p/--project` 接受项目目录名及相对路径，出现在议题命令前后均可，后置优先。同名项目通过 `项目/分类/名称` 或 `分类/名称` 消歧义。`--workspace <独立项目路径>` 直接读写其 `issues/`，也可直接传 `issues/_工作区` 路径。
- 两种布局均有 `open/`、`closed/`、`history/`，沿用 `.seq` 和 `.lock`。相对证据按所选项目根或工作区根解析。回执中的路径相对于 `--workspace` 所选入口根，直接传 `issues/_工作区` 时以其所属工作区为基准。
- `issue-list` 默认按目录只列进行中议题，`--all` 包含关闭档案。`issue-projects` 的 `items` 含 `project,total,open,selector`，其中 `open` 按正文状态统计，`selector` 可作 `-p` 参数。
- 工作台后端在 `/api/ws/issues/` 接受相同的 `ws` 和可选 `project`。总览为 `GET /api/ws/issues/projects?ws=<工作区路径>`。模型仓相关接口仍需已初始化的 ModelLedger 项目。
- `issue-import-legacy` 将旧版 `.modelledger/issues.json` 导入同一编号序列并返回 `mapping` 字段。旧 JSON 保留。导入前，`issue-list` 的 `legacy_count` 会显示待导入数量。

**原生议题操作**

`issue-workflow --help` 列出操作和直接参数。仍可使用 JSON 对象 `--fields`。同名字段以直接参数为准，`--body-file` 优先于 `--body`，从当前目录解析相对路径并读取 UTF-8 正文。`summary`、`compact`、`repair-layout` 须提供 `--expect`，`revise` 支持可选的 `--expect`，其值可取自最近一次 `hash` 或 `review-context`。整理和修复先用 `--dry-run` 检查。读操作接受短编号或文件名前缀，写操作使用四位编号。

```powershell
modelledger-agent --workspace $project issue-workflow review-context 0001
modelledger-agent --workspace $project issue-workflow review-context 0001 --entry P1-1
modelledger-agent --workspace $project issue-workflow show 0001 --current
modelledger-agent --workspace $project issue-workflow history 0001 --entry D1
modelledger-agent --workspace $project issue-workflow summary 0001 --by '设计师A' --expect '<替换为正文指纹>' --body-file .\summary.md
modelledger-agent --workspace $project issue-import-legacy
```

- 复审回执按 `mode` 区分 `short`、`entry` 和 `full`，都有 `chars`。短视图返回 `page,total_pages,total_rows,shown_rows,terminal_rows`、摘要过期原因及可复制执行的 `navigation`。`--all` 将终态纳入分页。`--full --older N` 在主文方案中往前选择，已归档版本可用 `show --plan`。
- `show --current` 返回 `current_decision`、`latest_impl` 和相应原文。`history --entry` 搜索讨论、方案、各记录的正文行，可直接展开对应编号的意见或记录。不带 `--entry` 时返回归档文件。
- 写入使用实际署名，拒绝字面 `unknown`。决定和关闭由决策人操作。`verify` 登记已取得的验收结果，`--cmd` 保存实际执行的命令。按完成关闭要求最新实施的最近一次验收通过，有当前决定的议题还要求该实施绑定当前决定。
- 整理预演返回原文指纹及归档位置。提交回执包含历史文件、独立备份路径及重复归档标记。布局不一致时，错误对象的 `diff` 给出差异。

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
