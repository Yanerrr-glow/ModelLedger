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
| **数据主权** | 依赖网盘同步或集中式托管平台 | **本地优先（Local-first）**，所有版本与议题数据保存在项目目录 `.modelledger/` 内 |

---

## 核心特性

### 离线工作台（无需启动 Rhino）

开箱即可使用，零第三方运行时依赖，适合日常项目浏览、版本归档与离线审阅：

- **项目目录与阶段归档**：统一浏览项目内的模型文件，支持按设计阶段整理归档。
- **版本快照与缓存预览**：无需打开 Rhino，即可查阅已保存版本的预览缩略图与图层清单（读取保存时生成的缓存）。
- **Grasshopper 参数对比**：离线解析 `.gh` / `.ghx` 文档结构，快速比对不同版本间的参数调整。
- **版本绑定审阅议题**：围绕具体模型版本与图层创建审阅议题、记录审阅评论与变更追溯。
- **自动化与 Agent 集成**：内置结构化 JSON 命令行接口（`modelledger-agent`），便于脚本调用与 AI Agent 接入审阅工作流。

### Rhino 实时协作（需连接 Rhino 8 + 官方 MCP 桥接）

连接运行中的 Rhino 后，解锁基于稳定图层与对象标识的精细化版本操作（配置方式见 [连接 Rhino](#连接-rhino)）：

- **图层级实时差异比对**：以底层图层与对象 ID 追踪跨版本几何变动，支持图层改名后的准确识别。
- **单图层局部恢复**：将指定图层回滚至任意历史版本，同时完整保留其余图层的最新修改。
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

### 2. 开始使用

打开工作台后，新建或打开任意项目文件夹，即可登记模型、保存版本并体验全部离线功能。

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

图层级实时差异、局部恢复和按图层签出/签入需要 ModelLedger 通过本机“桥接”操作正在运行的 Rhino。当前通过 McNeel 官方插件 [**Rhino-MCP-Platform**](https://mcneel.github.io/RhinoAI/) 实现（已验证版本 `0.3.0`，宿主 Rhino `8.36`）：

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

`modelledger-agent` 的完整参数与返回结构见 [Agent 命令说明](docs/Agent命令说明.md)，最短示例：

```powershell
modelledger-agent --workspace ./demo-project project-init --name '立面演示'
modelledger-agent --workspace ./demo-project issue-create --title '核对立面调整' --body '检查二版开窗' --author '设计师A'
modelledger-agent --workspace ./demo-project context --limit 10
```

---

## 数据存储与配置

| 内容 | 存储位置 | 说明 |
| --- | --- | --- |
| **项目版本、签出与议题** | `<项目目录>/.modelledger/` | 新建模型仓默认优先内置裸 Git 存储（`gitstore.git`）；本机无 Git 时自动回退为纯本地快照 |
| **工作台自身状态** | 安装版：`%LOCALAPPDATA%\ModelLedger`<br>源码运行：项目内 `temp/` | 保存最近打开列表、浏览器窗口配置等本地状态 |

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
- **离线查看依赖缓存**：未连接 Rhino 时展示的缩略图和图层清单来自保存版本时的缓存，并非实时读取模型文件。
- **自构建启动器未签名**：用 [`src/build_launcher.ps1`](src/build_launcher.ps1) 生成的 `ModelLedger.exe` 没有代码签名，Windows 可能弹出“未知发布者”或 SmartScreen 提示。

---

## 开发与测试

### 项目结构

```text
src/
  modelledger_ui.py        工作台网页服务
  modelledger_desktop.py   桌面窗口启动器
  workspace_store.py       项目存储：文件、模型、归档、议题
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
python -B 测试/verify_agent.py                      # Agent 接口离线闭环
python -B 测试/verify_agent.py --rhino-port 10500   # 有 Rhino 桥接时，复验真实图层差异
```

其余需要 Rhino 的验收脚本位于 [`测试/`](测试/) 目录。测试默认在 `temp/runs/` 下创建独立目录，通过后自动清理，失败时保留现场并打印路径；传入 `--keep-temp` 或设置 `MODELLEDGER_KEEP_TEMP=1` 可保留通过的目录，显式指定 `--out-dir` 时输出始终保存在指定目录。

---

## 许可证

本项目采用 [Apache License 2.0](LICENSE) 开源许可。界面中的部分图标来自 Feather Icons，保留其 [MIT 许可](docs/第三方许可.md)。
