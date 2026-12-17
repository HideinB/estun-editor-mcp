# estun-editor-mcp

给 **埃斯顿 EstunEditor（离线编程软件 V2.7.x）** 用的 [MCP](https://modelcontextprotocol.io/) server。

An MCP server for Estun Editor (offline robot programming IDE, V2.7.x): read workspace/programs/variables, compile-check, look up instructions, search project files, and write programs/variables through the Editor backend with automatic backups.

> 本工具面向**离线本地工程**：**没有**下载、运行、IO、连接控制器、点动的工具，不会碰真机。
> 写操作只改磁盘上的工程文件，全部经 EstunEditor 后端完成并先备份。
> 与埃斯顿官方无关，非官方社区项目。

## 特性

- **只读**：查看 Editor/工作空间/工程树、读程序、读变量、指令手册查询、离线全文搜索。
- **只编译校验**：调用后端 `EditorCompile(isCompileOnly=true)`，不写盘。
- **写操作**：保存/新建/删除程序、增删改变量（程序/工程/全局）、设置工作空间版本。
- **安全**：写前自动备份；保存前先预编译；保存失败自动用备份恢复；进程内串行加锁。
- 不硬编码命令编号：`window.API_CMD_TYPES` 在运行时从 Editor 页面动态读取。
- 无额外依赖：仅 `mcp` 与 `websocket-client`，Python 3.10+。

## 工作原理

```
MCP client ──stdio──▶ server/estun_editor_mcp.py
                          │  CEF DevTools CDP  http://127.0.0.1:9000
                          ▼
                 EstunEditor 页面 JS  ── window.qtClient.vue2QtMessage ──▶ Qt 后端
```

通过 EstunEditor 内置 CEF 的 CDP 端口在页面里执行 JS，再走它自己的 WebChannel 调 Qt 后端——也就是和编辑器 UI 走同一条链路。

## 环境要求

| 项目 | 要求 |
| --- | --- |
| 系统 | Windows（已在 Windows 10/11 实测） |
| EstunEditor | 运行中并已登录；V2.7.6 实测（页面版本 `iERV3.04_BASIC`） |
| Python | 3.10+（实测 3.12） |
| 依赖 | `mcp`、`websocket-client`（见 `requirements.txt`） |
| CDP | 默认 `http://127.0.0.1:9000`，可用 `ESTUN_EDITOR_CDP` 覆盖 |

## 安装

```powershell
git clone https://github.com/HideinB/estun-editor-mcp.git
cd estun-editor-mcp

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 可选：一键安装依赖 + 跑离线自检（用系统 python）
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

## 配置 MCP 客户端

stdio server 启动命令：

```
<python> -X utf8 <repo>\server\estun_editor_mcp.py
```

通用 `mcpServers` 配置示例（路径按你的实际位置修改）：

```json
{
  "mcpServers": {
    "estun": {
      "command": "C:\\path\\to\\estun-editor-mcp\\.venv\\Scripts\\python.exe",
      "args": ["-X", "utf8", "C:\\path\\to\\estun-editor-mcp\\server\\estun_editor_mcp.py"],
      "env": { "ESTUN_EDITOR_HOME": "D:\\Estun\\Editor" }
    }
  }
}
```

> OpenCode 用户：写在 `opencode.json` 的 `mcp.servers.estun` 下（`type: "local"`，`command` 为数组，`environment` 为环境变量对象）。

环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `ESTUN_EDITOR_HOME` | `D:\Estun\Editor` | EstunEditor 安装目录（`Workspaces`、`dist\static\config` 在其下） |
| `ESTUN_EDITOR_CDP` | `http://127.0.0.1:9000` | CEF DevTools 地址 |
| `ESTUN_MCP_BACKUPS` | `<repo>\backups` | 写操作备份目录 |

## 工具

| 工具 | 作用 |
| --- | --- |
| `estun_status` | Editor 是否运行、版本、CDP/QWebChannel 状态、命令数、工作空间列表 |
| `list_workspaces(include_programs=True)` | 工作空间 → 项目 → 程序（含 Editor 内部 `filePath`、是否 NGC/Blockly） |
| `list_programs(workspace="")` | 扁平程序清单；不填 workspace 列全部 |
| `read_program(program="", workspace="", project="", file_path="")` | 读程序文本（经 `GetFileContext`，连不上 Editor 时回退读磁盘，自动 UTF-8/GBK） |
| `read_vars(workspace="", program="", project="", scope="program")` | 读变量；`scope=program` 程序可见变量，`global`/`system`/`project` 对应 `_global.erd`/`_system.erd`/`prjglobal.erd` |
| `compile_program(program="", workspace="", project="", file_path="", code="", timeout_ms=15000)` | 只编译不保存；不传 `code` 编译当前程序，传 `code` 编译给定完整程序或程序体。返回 `ok` 与 `errors[{line,path,msg}]` |
| `write_program(program="", workspace="", project="", file_path="", code="", timeout_ms=15000)` | **保存程序**（整段覆盖）。`code` 为完整程序（`Start:` 开头、`End;` 结尾，与 `read_program` 返回一致） |
| `create_program(workspace, project, name, code="", group="", timeout_ms=15000)` | 新建程序（`AddProgram`）；传 `code` 则创建后立即保存，失败回滚 |
| `delete_program(program="", workspace="", project="", file_path="")` | 删除程序（`DeleteProgram`），先备份相关文件 |
| `add_var(var, scope="program", workspace="", program="", project="")` | 新增变量（`AddVar`），先备份 `.erd` |
| `modify_var(var_name, var, scope="program", ...)` | 修改变量（`ModifyVar`），只需给要改的字段；先备份 `.erd` |
| `delete_var(var_name, scope="program", ...)` | 删除变量（`DeleteVar`），先备份 `.erd`；不检查是否被程序引用 |
| `set_workspace_version(workspace, version_type, version_num, craft_type)` | 设置工作空间版本（`ModifyWorkspaceVersion`），先备份 `<ws>.ers` |
| `instruction_lookup(query="", name="", pack="", limit=20)` | 查指令说明；`name` 精确查参数，`query` 模糊搜，都空则列分类清单 |
| `grep_project(pattern, workspace="", regex=False, ignore_case=True, include="", max_results=100)` | 离线搜索项目文本文件（`.erp/.erd/.var/.ers/.mk/.jlt/.txt/.xml`），不需要 Editor |

`workspace` 参数会自动去掉 `S(ERV1.36_Pallet)` 这类显示后缀。

变量 `scope`：`program`（程序局部 `<prog>.erd`，需 `program`）/ `project`（`prjglobal.erd`，需 `project`）/ `global`（`_global.erd`）；`system`（`_system.erd`）只读。

常用变量 `type` 码：`0 INT, 1 REAL, 2 BOOL, 3 STRING, 5 INT数组, 6 REAL数组, 7 APOS, 9 CPOS, 12 TOOL, 13 USER, 14 SPEED, 15 ZONE, 16 DI, 17 DO, 18 AI, 19 AO, 31 PAYLOAD, 74 位置数组`；`class`：1 基本、3 IO、6 位置、8 系统。

变量对象示例：

```json
{
  "name": "MyInt",
  "type": 0,
  "class": 1,
  "value": { "value": 0, "saveflag": false },
  "note": ""
}
```

## 写操作须知

- **只支持普通 ERV `.erp` 程序**（`<ws>/Project/<工程>.er/<程序>.erp`）；`.jlt`（NGC/iER）与 `.xml`（Blockly）写操作未开放。
- **旧工作空间版本为空不能保存**：后端 `EditorCompile` 保存会报“指令缺少必要参数”等。先调用
  `set_workspace_version(workspace="...", version_type="ER", version_num="V1.36", craft_type="Pallet")`
  设置版本（可选值由 `GetWorkspaceVersionList` 校验，如 ER V1.33~V1.36、iER V3.01~V3.05）。
- **保存流程**：
  1. 格式化（保留输入缩进，去空行/行尾空白，补 `IF (`、`) THEN` 空格，字符串内不处理）
  2. 预编译校验（`isCompileOnly=true`，编译程序体，避免 backend 在部分程序上对 `Start:`/`End;` 报错）
  3. 备份当前 `.erp/.erd/.mk/.source`
  4. `EditorCompile(isCompileOnly=false)` 由 Editor 后端写盘
  5. 返回 `saved/ok/errors/backup`
- 预编译不通过不会调用保存，磁盘不变；保存失败会自动用备份恢复。
- 保存成功后后端把规范化文本写回花括号语法 `.erp`（如 `//`→`--`、位置参数→命名参数），并删除该程序的 `.source` 缓存。
- 备份目录：`<备份根>\<时间>-<操作>\<相对路径>`，每次写/删前都会留存原文件；失败恢复也不删除备份。
- 所有写操作在进程内串行加锁执行；删程序/删变量**不检查** `CALL` 或变量引用，删前先用 `grep_project` 确认。

## 自检

```powershell
# 离线单元测试（不需要 Editor）
.\.venv\Scripts\python.exe -X utf8 .\tests\offline_check.py

# 实时测试（需要 Editor 运行）
.\.venv\Scripts\python.exe -X utf8 .\tests\offline_check.py --live
```

`--live` 会临时把后端工作空间上下文切到所选工作空间；写测试只在复制出来的临时工作空间 `mcp_lab_test` 中进行，结束后删除，不改动原工程。默认自动挑选第一个 ERV `.erp` 工作空间，可用环境变量指定：

- `ESTUN_MCP_LIVE_WORKSPACE`：工作空间名
- `ESTUN_MCP_LIVE_PROJECT`：工程名（默认优先 `stow`，否则取第一个）
- `ESTUN_MCP_LIVE_PROGRAM`：程序名（默认优先 `main`，否则取第一个）

建议在**测试工程或工程副本**上跑 `--live`，不要直接对唯一的工作工程执行。

## 已知限制与注意事项

- `GetWorkspace` 会切换 Editor 后端当前工作空间上下文（且后端可能不回复请求，调用会等超时）；这是 `GetWorkspaceVars` / `_global.erd` 正常返回变量的前提，工具内部已自动调用。
- `EditorCompile`（包括只编译）会让 Editor 刷新工作空间目录下 `<ws>.ers` 的 `createtime` 元数据（程序内容不变）。
- 编译只做语法解析类检查：不验证 `CALL` 目标程序是否存在等语义，不要把 `ok=true` 当成语义完全正确。
- 磁盘 `.erp` 是 `WaitDI{IO=...,Val=...}` 花括号命名参数语法；Editor 的 `GetFileContext` 返回规范化文本（如 `WaitDI(G:allow_pick,1,0,0,L:INT0)`）。`read_program` 优先返回编辑器文本，回退磁盘时是原始文件内容。
- `write_program` 的简化格式化不重排缩进；不做程序重命名/复制。
- 未开放：`system` 变量（`_system.erd`）写入、NGC `.jlt` 写入、Blockly `.xml` 写入、程序重命名/复制，以及任何下载/运行/IO/连接控制器/点动操作。
- NGC（`iER…` 版本、`.jlt` 模块）只做了路径/读取的基础适配，**未实测**；当前实测以 ERV1.36 工作空间为主。
- 每次 `GetWorkspaceVars` / 编译都是通过 CDP 新开一条 WebSocket；失败时检查 EstunEditor 是否仍在运行、CDP 端口是否可访问。
- 界面与后端协议可能随 EstunEditor 版本变化，请先在离线环境验证。

## 许可

[MIT](LICENSE)

## 免责声明

本项目为非官方工具，与埃斯顿自动化（Estun Automation）无关联。使用本工具修改工程文件的风险由使用者自行承担；上真机前请在离线环境充分验证，并自行做好备份。
