<div align="center">

# ModelLedger

**给 Rhino 模型用的本地版本管理工具**

像 Git 管理代码那样，按**图层**管理 3D 模型的版本历史、多人分工与设计审阅。

![Version](https://img.shields.io/badge/version-0.1.0a1-orange)
![Platform](https://img.shields.io/badge/platform-Windows-0078D6)
![Python](https://img.shields.io/badge/python-3.12%2B-3776AB)
![Rhino](https://img.shields.io/badge/Rhino-8-801010)
![Dependencies](https://img.shields.io/badge/runtime%20deps-zero-brightgreen)
![License](https://img.shields.io/badge/license-Apache%202.0-blue)

[核心特性](#核心特性) · [工作原理](#工作原理) · [快速开始](#快速开始) · [连接 Rhino](#连接-rhino) · [CLI 与 Agent](#cli-与-agent-接口) · [已知边界](#已知边界) · [开发与测试](#开发与测试)

</div>

<!-- TODO：在这里放一张工作台截图或 GIF（只使用 数据/public 中的公开样例） -->

> [!NOTE]
> 当前为预发布版本 **`0.1.0a1`**，功能与接口仍会调整。目前仅在 **Windows + Python 3.12 + Rhino 8** 环境下完成验证。

---

## 为什么做 ModelLedger

与文本源码不同，`.3dm` 等二进制三维模型难以直接套用传统代码版本控制工具。在实际的建筑与空间设计项目中，模型迭代往往依赖整文件副本归档与人工口头分工，由此带来三类核心痛点：无法直观追踪几何变更并按需局部回退、多人并行修改同一模型时缺乏冲突隔离机制、设计审阅意见与模型版本相互脱节。

ModelLedger 引入面向三维模型的**图层级版本控制**机制：以**图层（Layer）**作为最小管理与协作单元，将快照历史、排他签出、差异校验、局部合并与版本绑定审阅整合为一套纯本地工作流，无需部署服务器或依赖云端账号。

| 维度 | 传统整文件管理 | ModelLedger |
| --- | --- | --- |
| **版本回溯** | 依赖手工另存整份 `.3dm`，难以比对差异或局部回退 | 自动维护版本历史，支持按图层对比变更并**精准恢复单个图层** |
| **并行协作** | 依赖人工口头约定分工，并发修改易发生整文件覆盖 | 支持按图层**签出 / 签入**，基于最新版本安全合并并拦截越权修改 |
| **审阅追溯** | 修改意见分散在即时通讯或截图中，难以对应具体版本 | 内置**审阅议题**，将讨论与批注直接锚定到具体模型版本及图层 |
| **数据主权** | 依赖网盘同步或集中式托管平台 | **本地优先（Local-first）**，模型版本保存在项目的 `.modelledger/`，议题保存在 `issues/` |

---

## 核心特性

### 离线工作台（无需启动 Rhino）

开箱即可使用，零第三方运行时依赖，适合日常项目浏览、版本归档与离线审阅：

- **项目目录与阶段归档**：统一浏览项目内的模型文件，支持按设计阶段整理归档。
- **版本快照与缓存预览**：无需打开 Rhino，即可查阅已保存版本的预览缩略图与图层清单（读取保存时生成的缓存）。
- **已存版本图层对比**：历史页默认将正式版本与上一个正式祖先比较，检查点与直接父节点比较，也可在「图层对比与局部恢复」任选两个已存版本。工作台复用快照的图层索引，显示更名、移动、内容和属性变化，以及发生变化的共享资源类别。
- **Grasshopper 参数对比**：离线解析 `.gh` / `.ghx` 文档结构，快速比对不同版本间的参数调整。
- **版本绑定审阅议题**：围绕具体模型版本与图层创建审阅议题、记录审阅评论与变更追溯。
- **自动化与 Agent 集成**：内置结构化 JSON 命令行接口（`modelledger-agent`），便于脚本调用与 AI Agent 接入审阅工作流。

### Rhino 实时协作（需连接 Rhino 8 + 官方 MCP 桥接）

连接运行中的 Rhino 后，解锁基于稳定图层与对象标识的精细化版本操作（配置方式见 [连接 Rhino](#连接-rhino)）：

- **工作文件图层对比**与**按需补建图层索引**：选择当前工作文件进行比较需要 Rhino。旧版本可在历史页单独补建图层索引，也可先查看缺失数量与预估耗时，再确认补建全部缺失索引。
- **单图层局部恢复**：在对应图层点击「局部恢复此图层…」，查看构件差异与安全核验，再生成确认副本并应用。
- **多人按图层签出与合并**：通过排他签出与三方校验机制支持多人并行编辑不同图层，并在最新版本上安全合入；遇到越权修改或暂不支持写回的复杂结构时明确阻断，避免静默破坏模型。

---

## 工作原理

```mermaid
flowchart LR
    V1["保存基线版本 (V1)"] --> CO["按图层签出"]
    CO --> EDIT["在 Rhino 中编辑"]
    EDIT --> DIFF["图层差异与越权校验"]
    DIFF --> CI["签入合并 (V2)"]
    V1 -.->|"按需回退"| RESTORE["单图层局部恢复"]
    CI -.->|"绑定版本与图层"| ISSUE["审阅议题"]
```

核心设计采用“**逻辑容器**”状态机（编辑 / 签出 / 合并），不同模型格式通过适配器接入，Rhino 以图层为逻辑容器。详见 [通用状态机契约](docs/通用状态机契约.md)。

---

## 快速开始

**环境要求**：Windows · [Python 3.12+](https://www.python.org/downloads/)（运行时仅依赖 Python 标准库，**无第三方依赖**）。

### 1. 安装并启动工作台

在项目根目录执行：

```powershell
python -m pip install .
modelledger-desktop
```

- `modelledger-desktop` 会优先调用本机的 Chrome 或 Edge 以独立桌面窗口打开工作台，找不到时自动回退到默认浏览器；
- 也可以执行 `modelledger` 启动本地网页服务并在浏览器中打开。

桌面版允许长时间挂机，页面暂停发送心跳时本地服务会继续运行。最后一个页面发出离开通知后，服务会等待 5 秒让刷新中的页面重新连接。浏览器崩溃或强制结束时可能没有离开通知，此时服务会留在后台，再次启动桌面版可复用它。

### 2. 开始使用

打开工作台后，新建或打开项目文件夹，即可登记模型、保存版本和管理议题。

### 在同一工作文件上探索分支

左侧版本树是固定目录，点击节点只查看，不改工作文件。每行一个节点，悬停显示缩略图，上下键逐个浏览，「回到当前」定位工作位置。检查点默认折叠在收录它的版本下，行尾数字可展开；分支缩进显示在分叉点上方，可整体收起。检查点选项在标题旁的「设置」里。

在模型的「预览与版本历史」选中节点，点「从这里继续」。工作台会先为磁盘上未记录的修改建立检查点，再替换工作文件。Rhino 须在线，当前工作文件有未保存修改或模型有活动签出时会阻止切换。继续保存或提交即可分叉。要切换到另一分支，在目录中选中它的末端节点，再点「从这里继续」。编辑父节点只改变树上关系，已有 Git 提交保持原样。

- 版本树「设置」中的手动保存自动检查点按模型记忆，默认开启。工作台打开项目后监视磁盘文件，写入稳定约两秒后检查内容。连续写入可能只捕获最后一次，其他程序写入同一路径也可能触发。工作台关闭期间只能在下次打开时补建最新一份。关闭此开关不会关闭 Agent、局部恢复、切换分支的保护。重新开启后从下一次保存开始。刷新模型详情可查看新增节点。遇到中断的 Agent 编辑等情况无法建立检查点时，模型详情会显示原因，处理后自动重试。
- 检查点保存完整快照，不进入 Git。点击「提交版本」提交磁盘工作文件，或从检查点「提交为正式版本」。Rhino 中的工作文件有未保存修改，或 Agent 编辑后尚未存盘时，会阻止提交磁盘文件，请先保存。提交非当前检查点会创建一个正式子节点，工作文件与当前位置保持不动。提交后可在树上查看跨分支图层变化，缺失的索引和预览可按需生成。
- 工作台打开项目和提交后检查到期节点，也可点「立即清理」。默认自正式版本收录起保留 7 天，可调整。未收录、已钉住、当前位置、分支末端、签出基线、阶段归档、议题模型引用和待处理恢复引用的检查点受保护。迁移导入的旧恢复副本收在版本树底部的「迁移恢复存档」，不算分支，自迁移起满保留期清理，钉住、被引用或已从中继续的除外。清理只移除到期快照，保留树上记录。旧仓按[迁移说明](docs/版本树迁移.md)先预览再确认。

已有 `issues/open/` 或 `issues/closed/` 的项目可以直接打开议题页。

<details>
<summary>其他启动方式：免安装直接运行 / 构建独立启动器</summary>

**直接从源码运行（不安装）：**

```powershell
python -B src/modelledger_desktop.py
```

**构建 Windows 独立启动器（`ModelLedger.exe`）：**

仓库提供构建脚本 [`src/build_launcher.ps1`](src/build_launcher.ps1)，用于生成本地桌面启动器（未进行代码签名，详见[已知边界](#已知边界)）。

</details>

---

## 连接 Rhino

比较当前工作文件、补建图层索引、局部恢复和按图层签出/签入需要 ModelLedger 通过本机“桥接”操作正在运行的 Rhino。当前通过 McNeel 官方插件 [**Rhino-MCP-Platform**](https://mcneel.github.io/RhinoAI/) 实现（已验证版本 `0.3.0`，宿主 Rhino `8.36`）：

1. 在 Rhino 的包管理器（`PackageManager`，即 Yak）中搜索并安装 **Rhino-MCP-Platform**；
2. 在需要操作的 Rhino 文档里执行命令 `MCPStart`，选择监听端口（默认 `10500`）；
3. 回到 ModelLedger 工作台，确认 Rhino 状态显示为在线。如使用非默认端口，启动时加 `--rhino-port <端口>`。

> [!WARNING]
> **安全提示**：`MCPStart` 开启后，插件会在本机端口接收请求并**在 Rhino 内执行任意 Python 脚本**。在它开启期间，本机上任何能访问该端口的程序都可以操控 Rhino 和你的文件。
> - 仅在需要时执行 `MCPStart`，用完及时关闭；
> - ModelLedger 自身仅连接 `127.0.0.1`，工作台网页服务也仅在本机地址上监听。

<details>
<summary>技术细节：Rhino-MCP-Platform 0.3.0 端口监听实测与核查方法</summary>

经对已验证版本 `0.3.0` 的 `RhinoAI.rhp` 静态核实与 Rhino 8.36 真机实测：

- 插件通过 Windows `http.sys`（`HttpListener`，在 `netstat` 中显示为 PID `4`）仅注册了回环 URL 前缀：`HTTP://127.0.0.1:10500:127.0.0.1/` 与 `HTTP://LOCALHOST:10500/` 及 `/AGENT/`；
- 由于 `http.sys` 在注册 `LOCALHOST` 时，会在 `netstat -ano | findstr :10500` 中同时显示 `0.0.0.0:10500` / `[::]:10500`（实际由内核按 `Host` 头过滤），建议配合以下命令确认未注册 `http://+:` 或 `http://*:` 通配前缀：

```powershell
netsh http show servicestate view=requestq | findstr 10500
```

</details>

<details>
<summary>接入其他自定义 Rhino 桥接</summary>

其他实现了相同接口的桥接同样可用：只需在本机 HTTP 端口接受 JSON-RPC `tools/call`，并提供在 Rhino 进程内执行的 `run_python` 工具。协议细节见 [`src/rhino_host.py`](src/rhino_host.py)。

</details>

---

## CLI 与 Agent 接口

安装后可直接调用以下命令（均支持 `--help`）：

| 命令 | 用途 |
| --- | --- |
| `modelledger-desktop` | 以独立桌面窗口打开工作台（推荐） |
| `modelledger` | 启动工作台网页服务；`--no-browser` 仅启动服务，`--port` 指定端口 |
| `modelledger-agent` | 给 AI Agent 或脚本使用的 JSON 接口：查询项目上下文、管理议题、比较版本差异 |
| `modelledger-repo` | 底层版本库操作：初始化、保存、签出、签入 |
| `modelledger-rhino` | Rhino 图层比较与恢复的实验命令 |
| `modelledger-rhino-mcp` | [实验性 Rhino MCP 入口](docs/Agent命令说明.md#rhino-自动恢复点)。各客户端接入后，在工作台右上角 Rhino 状态面板统一切换“由 ModelLedger 接管 Agent 编辑”，默认关闭 |
| `modelledger-rhino-router` | [多实例接入](docs/Agent命令说明.md#接入官方-router)。保留官方 slot，按文档定位工作空间，每次受管模型变更建立临时检查点 |

`modelledger-agent` 的完整参数与返回结构见 [Agent 命令说明](docs/Agent命令说明.md)，最短示例：

```powershell
modelledger-agent --workspace ./demo-project project-init --name '立面演示'
modelledger-agent --workspace ./demo-project issue-create --title '核对立面调整' --body '检查二版开窗' --author '设计师A'
modelledger-agent --workspace ./demo-project context --limit 10
```

---

## 项目议题

在工作台顶部打开「议题」。默认显示进行中的议题，勾选「包含已关闭」可查找已关闭记录。选中一条议题即可查看复审短视图，再从「议题操作」展开方案、讨论和历史，或记录本次操作。议题管理支持 Rhino 离线使用，比较模型引用需要 Rhino 在线。

| 能力 | 旧版 ModelLedger | 当前工作台 |
| --- | --- | --- |
| 入口与存储 | Agent 读写 `.modelledger/issues.json` | 工作台后端和 Agent 共用项目根 `issues/` 与工作区根 `issues/_工作区/`，沿用 Markdown、编号和写入锁 |
| 复审与历史 | 模型引用及评论分页 | 摘要过期原因、可执行的翻页与展开命令、方案修订、正文行引用检索、意见状态和讨论归档 |
| 状态流转 | 新建后保持开启 | 决定、实施和验收逐级绑定。完成关闭检查最新实施的最近一次验收，有决定时再检查实施绑定 |
| 模型附件 | Agent 可绑定版本和图层 | 工作台与 Agent 均可绑定两个模型版本、写依据审阅并比较图层差异 |

安装包独立实现这一流程。在同一个工作区项目里，两边依据落盘文件互通，外部 CLI 写入后点「刷新」可立即读取。项目议题互通使用本机共享文件，跨机器传输由项目文件的同步方式决定。

Agent 的 `--workspace` 可传独立项目路径或整个工作区路径。传整个工作区时，默认读取 `_工作区`，用 `-p/--project` 选择项目名、`项目/分类/项目名` 或 `分类/项目名`。同名时返回歧义并列出候选。工作台后端的 `/api/ws/issues/` 接口通过 `ws` 传根路径，通过可选的 `project` 选择项目。入口、选项及 JSON 字段见 [Agent 命令说明](docs/Agent命令说明.md)。

```powershell
# 替换示例工作区路径、项目名和议题编号
modelledger-agent --workspace 'E:/示例工作区' issue-projects
modelledger-agent --workspace 'E:/示例工作区' issue-workflow review-context 0001
modelledger-agent --workspace 'E:/示例工作区' -p 示例项目 issue-workflow review-context 0019
modelledger-agent --workspace 'E:/示例工作区' -p 示例项目 issue-workflow show 0019 --current
```

议题列表默认只列仍在 `open/` 的文件，CLI 加 `--all` 包含关闭档案。复审短视图每页最多 3000 个 Unicode 字符，显示分页、隐藏终态数及摘要过期原因。JSON 提供 `page`、`total_pages`、`total_rows`、`shown_rows`、`terminal_rows`、`mode`、`chars` 和 `navigation`。工作流可直接使用 `--by`、`--body-file`、`--expect` 等参数，先以 `--dry-run` 检查整理及结构修复。提交先写历史并校验原文，再更新主文件，每次尝试独立备份到对应根的 `temp/issue-backups/`。

旧版项目可在议题页点「导入旧议题」。导入保留旧 JSON、原正文、署名、时间、模型引用及审阅请求键，按照共用编号分配新编号并显示映射。重复导入返回相同映射。

---

## 数据存储与配置

| 内容 | 存储位置 | 说明 |
| --- | --- | --- |
| **项目版本与签出** | `<项目目录>/.modelledger/` | 新建模型仓默认优先内置裸 Git 存储（`gitstore.git`）；本机无 Git 时自动回退为纯本地快照 |
| **项目议题** | `<项目目录>/issues/` | `open/`、`closed/`、`history/` 保存 Markdown，`.seq` 分配编号，`.lock` 协调写入 |
| **工作台自身状态** | 安装版：`%LOCALAPPDATA%\ModelLedger`<br>源码运行：项目内 `temp/` | 保存最近打开列表、浏览器窗口配置等本地状态 |

保存时分块复制模型，并复核源文件和快照。Git 后端直接从候选文件写入对象，恢复时先写入目标目录的临时文件，校验 SHA-256 并刷盘后再原子替换。旧仓可直接使用。大文件可能以标准 Git 包文件存储，请保留整个 `gitstore.git`。检查点仍占用一份完整快照的磁盘空间，恢复时需为临时文件预留空间。Git 快照写入和恢复的超时按文件大小计算，基础 60 秒，每 8 MiB 再加 1 秒，不足 8 MiB 按 8 MiB 计。一般查询仍限 60 秒。Rhino 解析模型另需内存。

Git 发布时，主引用、版本引用和中断恢复标记一起更新。查看状态、建立检查点或提交时，系统会在事务锁内核对标记。若账本已登记同一提交，只移除相符的标记。未登记时，只有正式版本历史、发布前的主引用和中断时的两个引用都能核对，才会撤回未完成的引用更新。新标记允许期间新增检查点和修改草稿。旧标记仍要求原账本字节完全一致。

如果工作台显示「提交恢复待核对」，仍可查看可读的版本和建立本地检查点。正式发布、历史编辑、清理与迁移暂缓。请先确认 Git 可用，再刷新模型详情。若警告持续，请保留整个模型仓，核对账本及 Git 引用，勿手动删除标记或对象。旧仓没有标记的历史异常、旧标记生成后账本有变化的情况可能需要人工处理。若显示「模型状态无法读取」，该模型的版本和签出情况未知，概览仅统计可读模型的签出及工作文件变更，其余模型仍可查看。

暂存目录由系统文件锁保护。重新取得事务锁时，仅回收带有效归属标记且已无人使用的 stage-* 和 Git .blob-*。旧目录、异常链接及已移入快照目录的未登记文件保留，可能占用额外磁盘空间。

<details>
<summary>环境变量配置</summary>

| 环境变量 | 作用 | 可选值 / 示例 |
| --- | --- | --- |
| `MODELLEDGER_STORAGE` | 控制新建模型仓的存储后端 | `auto`（默认）\| `git` \| `local` |
| `MODELLEDGER_STATE_DIR` | 覆盖工作台自身状态的保存目录 | 任意本地目录路径 |
| `MODELLEDGER_KEEP_TEMP` | 保留通过测试后的临时运行目录 | 设为 `1` 时启用 |

</details>

---

## 已知边界

- **签出不会锁定 Rhino 界面**：签出后，Rhino 不会阻止你编辑未签出的图层；越权修改会在签入时被拦截。
- **部分内容暂不支持写回**（遇到时会明确阻断，而不是静默出错）：块定义修改、嵌套块、图层自身属性修改、第三方插件的专有数据、未映射的材质和组。
- **仅验证了单机本地仓库**：多台电脑共享同一仓库时的跨机锁，以及断电后残留临时文件的自动回收尚未实现。
- **密集网格的图层索引**：项目工作台登记、普通提交或提升检查点时，若文件内网格顶点合计达到 10 万（块定义中的网格只计一次），即保存完整快照、预览和图层清单，详细对比索引留待按需生成。提升检查点时若已有与快照摘要、算法版本和图层结构匹配的索引，会直接沿用。连接 Rhino 后在版本历史选择「补建图层索引」或「补建全部缺失索引」。补建会读取已存快照，耗时随几何复杂度变化。此优化不改变签入检查、局部恢复保护或 Agent 编辑保护。
- **离线查看依赖缓存**：有效图层索引绑定快照 SHA-256 和算法版本。缺少索引时，界面说明摘要比较的核对范围。摘要未发现变化不代表几何相同。任一版本缺少图层清单时，图层仍显示「未核实」。
- **提交期间的并发修改**：普通提交在工作台项目锁外复制文件并向 Rhino 请求预览。发布前再次核对模型登记、当前版本、签出、未保存状态和文件内容。若监听器刚为这次相同的保存添加了直接子检查点，提交会接在该检查点之后。其他版本冲突请刷新后核对。
- **自构建启动器未签名**：用 [`src/build_launcher.ps1`](src/build_launcher.ps1) 生成的 `ModelLedger.exe` 没有代码签名，Windows 可能弹出“未知发布者”或 SmartScreen 提示。

---

## 开发与测试

### 项目结构

```text
src/
  modelledger_ui.py        工作台网页服务
  modelledger_desktop.py   桌面窗口启动器
  workspace_store.py       项目存储：文件、模型、归档、议题
  workspace_issues.py      原生议题管理与状态流转
  ledger_core.py           版本核心：保存、签出、签入、合并
  rhino_*.py               与 Rhino 通信及在 Rhino 内执行的脚本
  gh_archive.py            Grasshopper 文件读取与参数比较
  modelledger_agent.py     Agent JSON 命令接口
  ui/                      工作台前端资源
测试/                      契约测试与端到端验收脚本
数据/public/               可公开分发的合成样例模型
docs/                      设计文档、接口说明与第三方许可
```

**相关文档**：[通用状态机契约](docs/通用状态机契约.md) · [Agent 命令说明](docs/Agent命令说明.md) · [公开样例说明](数据/public/README.md) · [第三方许可](docs/第三方许可.md)

### 运行测试

```powershell
python -B 测试/contract_suite.py                    # 核心契约测试，无需 Rhino
python -B 测试/verify_version_tree.py               # 开关、重启、引用保护和分支
python -B 测试/verify_history_migration.py          # 旧仓迁移、回退与清理
python -B 测试/verify_rhino_tree.py <独立测试端口>  # 仅限可切换文档的独立 Rhino 实例
python -B 测试/verify_layer_changes.py              # 离线图层粗比、缓存和调用计数
python -B 测试/verify_agent.py                      # Agent 接口离线闭环
python -B 测试/verify_issues.py                     # 原生议题工作台 HTTP 与存储闭环
python -B 测试/verify_issue_workflow.py             # 旧议题自检移植与 P2 临时夹具
python -B 测试/verify_agent.py --rhino-port 10500   # 有 Rhino 桥接时，复验真实图层差异
```

议题引擎的五处真实根只读对照及复现命令见 [P2 报告](分析记录/工作区0001/P2报告.md)。

其余需要 Rhino 的验收脚本位于 [`测试/`](测试/) 目录。测试默认在 `temp/runs/` 下创建独立目录，通过后自动清理，失败时保留现场并打印路径；传入 `--keep-temp` 或设置 `MODELLEDGER_KEEP_TEMP=1` 可保留通过的目录，显式指定 `--out-dir` 时输出始终保存在指定目录。

---

## 许可证

本项目采用 [Apache License 2.0](LICENSE) 开源许可。界面中的部分图标来自 Feather Icons，保留其 [MIT 许可](docs/第三方许可.md)。
