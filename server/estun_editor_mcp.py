# -*- coding: utf-8 -*-
"""Estun Editor MCP server (EstunEditor V2.7.x, offline programming).

Transport: MCP stdio <-> CEF CDP http://127.0.0.1:9000 <-> Editor page JS
           <-> window.qtClient.vue2QtMessage (Qt WebChannel) -> Qt backend.

Iron rules:
  * offline only: this server exposes NO download / run / IO / connect-to-controller / jog tool.
  * every write goes through the Editor backend (AddProgram / EditorCompile / AddVar ...), not hand-edited disk files;
    files touched by a write are backed up under BACKUP_DIR first.
  * compile_program only sends EditorCompile with isCompileOnly=true; nothing is saved to disk.
  * workspace tree/var reads go through the live Editor; disk reads (GBK/UTF-8 tolerant) are a fallback for grep and offline read.
"""
import fnmatch
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

import websocket
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

EDITOR_HOME = Path(os.environ.get("ESTUN_EDITOR_HOME", r"D:\Estun\Editor"))
WORKSPACES_DIR = EDITOR_HOME / "Workspaces"
CONFIG_DIR = EDITOR_HOME / "dist" / "static" / "config"
CDP_HTTP = os.environ.get("ESTUN_EDITOR_CDP", "http://127.0.0.1:9000").rstrip("/")
BACKUP_DIR = Path(os.environ.get("ESTUN_MCP_BACKUPS", str(Path(__file__).resolve().parent.parent / "backups")))
DEFAULT_TIMEOUT_MS = 15000
TEXT_EXTS = {".erp", ".erd", ".var", ".ers", ".mk", ".jlt", ".txt", ".xml"}
_WRITE_LOCK = threading.Lock()

mcp = FastMCP(
    "estun-editor",
    instructions=(
        "Estun Editor（埃斯顿机器人离线编程软件）MCP：读状态/工程树/程序/变量、只编译校验、指令查询、离线搜索；"
        "写操作包括保存/新建/删除程序、增删改变量、设置工作空间版本，全部走 Editor 后端并先备份，不碰真机。"
        "没有下载、运行、IO、连接控制器的工具。写程序请用 read_program 得到的编辑器语法（Start: ... End;），"
        "旧工作空间（GetWorkspace 的 currentVersion 为空）需先用 set_workspace_version 设置版本才能保存程序。"
    ),
)

_JS_BRIDGE = r"""
(function(){
  if(!window.__estunMcp){ window.__estunMcp = {pending:{}, listening:false}; }
  var M = window.__estunMcp;
  if(!M.listening){
    if(!window.qtClient || !window.qtClient.Qt2VueMessage || !window.qtClient.vue2QtMessage){
      return Promise.resolve(JSON.stringify({__error:'qtClient 未就绪'}));
    }
    M.listening = true;
    window.qtClient.Qt2VueMessage.connect(function(msg){
      try { var o = JSON.parse(msg); } catch(e){ return; }
      var p = M.pending[o && o.uID];
      if(!p) return;
      delete M.pending[o.uID];
      clearTimeout(p.timer);
      p.resolve(o);
    });
  }
  return new Promise(function(resolve){
    var payload = __PAYLOAD__;
    var uid = 10000000 + Math.floor(Math.random()*80000000);
    while(M.pending[uid]){ uid = 10000000 + Math.floor(Math.random()*80000000); }
    payload.uID = uid;
    var timer = setTimeout(function(){ delete M.pending[uid]; resolve(JSON.stringify({__timeout:true, cmdType:payload.cmdType})); }, __TIMEOUT__);
    M.pending[uid] = {timer:timer, resolve:function(o){
      try { resolve(JSON.stringify(o)); } catch(e){ resolve(JSON.stringify({__error:String(e)})); }
    }};
    try { window.qtClient.vue2QtMessage(JSON.stringify(payload)); }
    catch(e){ delete M.pending[uid]; clearTimeout(timer); resolve(JSON.stringify({__error:String(e)})); }
  });
})()
"""

_CMD_TYPES = None


def _cdp_target() -> dict:
    try:
        with urlopen(CDP_HTTP + "/json/list", timeout=3) as resp:
            targets = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise ToolError(f"连不上 Estun Editor（{CDP_HTTP}），请先启动 EstunEditor。原因: {exc}")
    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not pages:
        raise ToolError("Estun Editor 页面目标不存在（/json/list 里没有 page）")
    for t in pages:
        if "index.html" in (t.get("url") or "") or "Estun" in (t.get("title") or ""):
            return t
    return pages[0]


def _cdp_eval(expression: str, timeout_s: float = 20.0):
    target = _cdp_target()
    try:
        ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=timeout_s, suppress_origin=True)
    except Exception as exc:
        raise ToolError(f"连接 Editor 调试通道失败: {exc}")
    try:
        ws.send(json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "awaitPromise": True, "returnByValue": True},
        }, ensure_ascii=False))
        deadline = time.time() + timeout_s
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise ToolError("等待 Editor 页面响应超时")
            ws.settimeout(left)
            try:
                msg = json.loads(ws.recv())
            except websocket.WebSocketTimeoutException:
                raise ToolError("等待 Editor 页面响应超时")
            if msg.get("id") != 1:
                continue
            if "error" in msg:
                raise ToolError(f"CDP 错误: {msg['error']}")
            result = msg.get("result") or {}
            if result.get("exceptionDetails"):
                details = result["exceptionDetails"]
                text = (details.get("exception") or {}).get("description") or details.get("text") or str(details)
                raise ToolError(f"Editor 页面脚本异常: {text}")
            return (result.get("result") or {}).get("value")
    finally:
        try:
            ws.close()
        except Exception:
            pass


def _cmd_types() -> dict:
    global _CMD_TYPES
    if _CMD_TYPES:
        return _CMD_TYPES
    raw = _cdp_eval("JSON.stringify(window.API_CMD_TYPES || null)")
    if not raw:
        raise ToolError("Editor 页面里没有 window.API_CMD_TYPES（可能还没加载完成）")
    _CMD_TYPES = json.loads(raw)
    return _CMD_TYPES


def _call_raw(payload: dict, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict:
    js_payload = json.dumps(payload, ensure_ascii=False)
    js_payload = js_payload.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    expr = _JS_BRIDGE.replace("__PAYLOAD__", js_payload).replace("__TIMEOUT__", str(int(timeout_ms)))
    raw = _cdp_eval(expr, timeout_s=timeout_ms / 1000.0 + 8)
    if not isinstance(raw, str):
        raise ToolError(f"Editor 返回异常: {raw!r}")
    res = json.loads(raw)
    if res.get("__timeout"):
        raise ToolError(f"Estun Editor 在 {timeout_ms} ms 内没有回复（cmdType={payload.get('cmdType')}）")
    if res.get("__error"):
        raise ToolError(f"与 Editor 页面通信失败: {res['__error']}")
    return res


def _call_api(name: str, extra: dict = None, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict:
    types = _cmd_types()
    if name not in types:
        raise ToolError(f"当前 Estun Editor 不支持命令 {name}")
    payload = {"cmdType": types[name]}
    if extra:
        payload.update(extra)
    return _call_raw(payload, timeout_ms)


def _norm_ws(ws: str) -> str:
    return re.sub(r"\(.*\)$", "", (ws or "").strip())


def _workspace_names() -> list:
    res = _call_api("GetWorkspaceNames")
    out = []
    for raw in res.get("nameList") or []:
        m = re.match(r"^(.*?)\((.*)\)$", raw)
        if m:
            out.append({"name": m.group(1), "raw": raw, "version": m.group(2)})
        else:
            out.append({"name": raw, "raw": raw, "version": ""})
    return out


def _get_workspace(ws: str) -> dict:
    # NOTE: this backend call also makes the workspace the active tree context; without it
    # GetWorkspaceVars / _global.erd can come back empty after other commands.
    res = _call_api("GetWorkspace", {"workspaceName": ws})
    msg = res.get("msg")
    if not isinstance(msg, dict):
        raise ToolError(f"读取工作空间 {ws} 失败: {res}")
    local = msg.get("local")
    if isinstance(local, dict):
        local = local.get("children") or []
    local = local or []
    for item in local:
        if item.get("wsName") == ws:
            return item
    if local:
        return local[0]
    raise ToolError(f"工作空间 {ws} 不存在或没有本地内容")


def _iter_programs(ws: str, ws_obj: dict) -> list:
    version = ws_obj.get("currentVersion") or ""
    is_ngc = "iER" in version
    blockly = bool(ws_obj.get("isBlockly"))
    out = []
    for proj in ws_obj.get("project") or []:
        pj = proj.get("pjName", "")
        if is_ngc:
            for mod in proj.get("module") or []:
                modname = mod.get("modName", "")
                out.append({
                    "workspace": ws,
                    "project": pj,
                    "program": modname,
                    "path": f"{ws}/Project/{pj}/{modname}.jlt",
                    "functions": mod.get("function") or [],
                    "isNGC": True,
                    "isBlockly": blockly,
                    "version": version,
                })
            continue
        pdir = f"{pj}.er"
        for prog in proj.get("program") or []:
            name = prog if isinstance(prog, str) else (prog.get("name") or prog.get("progName") or "")
            if not name:
                continue
            ext = ".xml" if blockly else ".erp"
            out.append({
                "workspace": ws,
                "project": pj,
                "program": name,
                "path": f"{ws}/Project/{pdir}/{name}{ext}",
                "isNGC": False,
                "isBlockly": blockly,
                "version": version,
            })
    return out


def _all_programs(workspace: str = None) -> list:
    if workspace:
        return _iter_programs(workspace, _get_workspace(workspace))
    out = []
    for info in _workspace_names():
        ws = info["name"]
        try:
            out.extend(_iter_programs(ws, _get_workspace(ws)))
        except ToolError:
            continue
    return out


def _resolve_program(program: str = "", workspace: str = "", project: str = "", file_path: str = "") -> str:
    raw = (file_path or program or "").strip().replace("\\", "/")
    if not raw:
        raise ToolError("请提供 program（程序名或 Editor 路径）或 file_path")
    prefix = str(WORKSPACES_DIR).replace("\\", "/") + "/"
    if raw.startswith(prefix):
        raw = raw[len(prefix):]
    raw = re.sub(r"^(Local/|Workspaces/)", "", raw)
    if "/" in raw:
        return raw
    prog = raw[:-4] if raw.lower().endswith((".erp", ".xml", ".jlt")) else raw
    ws = _norm_ws(workspace) if workspace else None
    proj = project.strip() if project else ""
    matches = [e for e in _all_programs(ws) if e["program"] == prog and (not proj or e["project"] == proj)]
    if not matches:
        raise ToolError(f"找不到程序 {prog!r}（workspace={workspace or '全部'}, project={project or '全部'}）；先用 list_programs 看看")
    if len(matches) > 1:
        cands = ", ".join(e["path"] for e in matches[:10])
        raise ToolError(f"程序名 {prog!r} 不唯一，请指定 workspace/project 或直接传 file_path；候选: {cands}")
    return matches[0]["path"]


def _read_text_file(path: Path) -> str:
    data = path.read_bytes()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _read_program_text(path: str):
    err = None
    ws = path.split("/")[0]
    try:
        _get_workspace(ws)
        res = _call_api("GetFileContext", {"isRemote": False, "isRefresh": False, "msg": {"filePath": path}})
        if res.get("fileContext") is not None and not res.get("err"):
            return res["fileContext"], "editor"
        err = res
    except ToolError as exc:
        err = str(exc)
    disk = WORKSPACES_DIR / Path(*path.split("/"))
    if disk.is_file():
        return _read_text_file(disk), f"disk:{disk}"
    raise ToolError(f"读取程序 {path} 失败: {err}")


def _strip_envelope(text: str):
    """Return (body, line_offset, has_envelope) for a Start:/End; wrapped program."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    nonempty = [i for i, l in enumerate(lines) if l.strip()]
    if not nonempty:
        return "", 0, False
    i0, i1 = nonempty[0], nonempty[-1]
    if lines[i0].strip() == "Start:" and lines[i1].strip() == "End;":
        return "\n".join(lines[i0 + 1:i1]), i0 + 1, True
    return "\n".join(lines[i0:i1 + 1]), i0, False


def _format_code_segment(seg: str) -> str:
    seg = re.sub(r"\b(IF|ELSIF|WHILE|FOR|SWITCH|CASE|DEFAULT)\s*\(", r"\1 (", seg)
    seg = re.sub(r"\)\s*THEN\b", ") THEN", seg)
    return seg


def _format_program_code(text: str) -> str:
    """Minimal port of CodeEditor.formatCode: only spacing the backend save parser cares about, string-aware."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        indent = line[:len(line) - len(line.lstrip())]
        parts = re.split(r'("(?:\\.|[^"\\])*")', stripped)
        for i in range(0, len(parts), 2):
            parts[i] = _format_code_segment(parts[i])
        out.append(indent + "".join(parts))
    return "\n".join(out) + "\n"


def _flatten_errors(res: dict, line_offset: int = 0) -> list:
    errors = []
    for group in res.get("errMsg") or []:
        items = group.get("errors") if isinstance(group, dict) and "errors" in group else [group]
        for item in items or []:
            if isinstance(item, dict):
                line = item.get("errLine")
                if isinstance(line, int) and line_offset:
                    line += line_offset
                errors.append({"line": line, "path": item.get("errPath"), "msg": item.get("msg")})
    return errors


def _compile_check(path: str, text: str, timeout_ms: int = DEFAULT_TIMEOUT_MS):
    """Compile-only check. Compiles the body without the outer Start:/End; wrapper because the
    backend's compile-only parser rejects those two lines on some programs; error lines are shifted back."""
    types = _cmd_types()
    if "EditorCompile" not in types:
        raise ToolError("当前 Estun Editor 不支持 EditorCompile")
    body, offset, has_env = _strip_envelope(text)
    to_compile = body if has_env else text
    if has_env and not body.strip():
        return True, [], {"cmdType": types["EditorCompile"], "err": 0}
    payload = {
        "cmdType": types["EditorCompile"],
        "isCompileOnly": True,
        "filePath": path,
        "isNGC": path.endswith(".jlt"),
        "fileContext": to_compile,
        "isBlockly": path.endswith(".xml"),
        "isCurrent": False,
    }
    res = _call_raw(payload, timeout_ms)
    ok = not bool(res.get("err"))
    return ok, ([] if ok else _flatten_errors(res, offset)), res


def _require_erp_path(path: str) -> None:
    if not path.lower().endswith(".erp") or "/Project/" not in path:
        raise ToolError(f"写操作仅支持普通 ERV .erp 程序（不支持 NGC .jlt 或 Blockly .xml）: {path}")


def _program_rel_files(path: str) -> list:
    parts = path.split("/")
    stem = parts[-1].rsplit(".", 1)[0]
    dir_rel = "/".join(parts[:-1])
    return [f"{dir_rel}/{stem}{ext}" for ext in (".erp", ".erd", ".mk", ".source")]


def _backup_files(rel_paths: list, label: str):
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{label}-{time.time_ns() % 1000000:06d}"
    dest = BACKUP_DIR / stamp
    dest.mkdir(parents=True, exist_ok=True)
    existed = set()
    for rel in rel_paths:
        src = WORKSPACES_DIR / Path(*rel.split("/"))
        if src.is_file():
            target = dest / Path(*rel.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            existed.add(rel)
    return str(dest), existed


def _restore_files(backup_dir: str, rel_paths: list, existed: set) -> None:
    dest = Path(backup_dir)
    for rel in rel_paths:
        target = WORKSPACES_DIR / Path(*rel.split("/"))
        src = dest / Path(*rel.split("/"))
        if rel in existed and src.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
        elif rel not in existed and target.is_file():
            try:
                target.unlink()
            except OSError:
                pass


def _ws_version(ws: str):
    ws_obj = _get_workspace(ws)
    return (ws_obj.get("currentVersion") or ""), ws_obj


def _legacy_version_error(ws: str) -> ToolError:
    return ToolError(
        f"工作空间 {ws} 的版本为空（旧格式，currentVersion=''），Editor 后端会拒绝保存程序（报“指令缺少必要参数”）。"
        f"请先调用 set_workspace_version(workspace={ws!r}, version_type='ER', version_num='V1.36', craft_type='Pallet') "
        f"之类设置版本（会修改并备份 {ws}.ers），再保存程序。"
    )


def _var_erd_path(scope: str, workspace: str, program: str = "", project: str = "") -> str:
    scope = (scope or "program").strip().lower()
    if scope == "system":
        raise ToolError("系统变量文件 _system.erd 为只读，MVP 不开放修改")
    ws = _norm_ws(workspace) if workspace else ""
    if scope == "program":
        path = _resolve_program(program, workspace, project)
        _require_erp_path(path)
        return path[:-4] + ".erd"
    if not ws:
        raise ToolError("请提供 workspace")
    if scope == "global":
        return f"{ws}/Project/_global.erd"
    if scope == "project":
        if not project:
            raise ToolError("scope=project 需要提供 project（工程名）")
        return f"{ws}/Project/{project}.er/prjglobal.erd"
    raise ToolError("scope 只能是 program / project / global（system 只读）")


def _find_var(erd_path: str, name: str):
    _get_workspace(erd_path.split("/")[0])
    res = _call_api("GetFileContext", {"isRemote": False, "isRefresh": False, "msg": {"filePath": erd_path}})
    msg = res.get("msg") if isinstance(res.get("msg"), dict) else {}
    for v in msg.get("Variables") or []:
        if isinstance(v, dict) and v.get("name") == name:
            return v
    return None


def _clean_var(v: dict) -> dict:
    return {k: v[k] for k in ("akaName", "class", "name", "note", "type", "value") if k in v}


def _res_err_text(res: dict) -> str:
    return json.dumps({k: v for k, v in res.items() if k != "uID"}, ensure_ascii=False)[:600]


@mcp.tool()
def estun_status() -> str:
    """检查 Estun Editor 是否在运行、CDP/QWebChannel 通道是否可用、当前版本与工作空间列表。"""
    target = _cdp_target()
    raw = _cdp_eval(
        "JSON.stringify({title: document.title, href: location.href,"
        " cmdCount: (window.API_CMD_TYPES ? Object.keys(window.API_CMD_TYPES).length : 0),"
        " qtBridge: !!(window.qtClient && window.qtClient.vue2QtMessage)})"
    )
    info = json.loads(raw)
    q = parse_qs(urlparse(info.get("href") or "").query)
    out = {
        "editor": "running",
        "cdp": CDP_HTTP,
        "page_title": info.get("title"),
        "version": (q.get("currentVersion") or [""])[0],
        "runtime": (q.get("RuntimeVersion") or [""])[0],
        "qt_bridge": info.get("qtBridge"),
        "cmd_types": info.get("cmdCount"),
        "editor_home": str(EDITOR_HOME),
    }
    try:
        out["workspaces"] = _workspace_names()
    except ToolError as exc:
        out["workspaces_error"] = str(exc)
    return json.dumps(out, ensure_ascii=False, indent=2)


@mcp.tool()
def list_workspaces(include_programs: bool = True) -> str:
    """列出 Estun Editor 的工作空间，以及每个工作空间的项目和程序（含 Editor 内部 filePath）。"""
    result = []
    for info in _workspace_names():
        ws = info["name"]
        item = {"workspace": ws, "raw": info["raw"], "version": info["version"]}
        try:
            ws_obj = _get_workspace(ws)
            version = ws_obj.get("currentVersion") or ""
            item["currentVersion"] = version
            item["isNGC"] = "iER" in version
            item["isBlockly"] = bool(ws_obj.get("isBlockly"))
            item["projects"] = [p.get("pjName") for p in ws_obj.get("project") or []]
            if include_programs:
                item["programs"] = _iter_programs(ws, ws_obj)
        except ToolError as exc:
            item["error"] = str(exc)
        result.append(item)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
def list_programs(workspace: str = "") -> str:
    """列出工作空间里的所有程序（不填 workspace 则列出全部）。返回 JSON 数组，path 是 Editor 内部 filePath。"""
    ws = _norm_ws(workspace) if workspace else None
    return json.dumps(_all_programs(ws), ensure_ascii=False, indent=2)


@mcp.tool()
def read_program(program: str = "", workspace: str = "", project: str = "", file_path: str = "") -> str:
    """读取程序文本（.erp）。program 可填程序名（如 main，需唯一或配合 workspace/project），也可直接填 Editor 内部路径或 file_path。优先经 Editor 后端读取（编辑器规范语法）；连不上 Editor 时回退读磁盘。只读，不修改工程。"""
    path = _resolve_program(program, workspace, project, file_path)
    content, source = _read_program_text(path)
    return json.dumps({"filePath": path, "source": source, "chars": len(content), "content": content}, ensure_ascii=False, indent=2)


@mcp.tool()
def read_vars(workspace: str = "", program: str = "", project: str = "", scope: str = "program") -> str:
    """读取变量表。scope=program：程序可见变量（GetWorkspaceVars，需 program）；scope=global：_global.erd；scope=system：_system.erd；scope=project：项目的 prjglobal.erd（需 project）。返回后端原始变量对象（name/type/class/note/value 等）。"""
    scope = (scope or "program").strip().lower()
    ws = _norm_ws(workspace) if workspace else ""
    if scope == "program":
        path = _resolve_program(program, workspace, project)
        ws = path.split("/")[0]
        _get_workspace(ws)
        res = _call_api("GetWorkspaceVars", {"filePath": path, "functionName": ""})
        variables = res.get("variables") or []
        return json.dumps({"scope": "program", "filePath": path, "count": len(variables), "variables": variables}, ensure_ascii=False, indent=2)
    if not ws and program:
        ws = _resolve_program(program, workspace, project).split("/")[0]
    if not ws:
        raise ToolError("请提供 workspace")
    _get_workspace(ws)
    if scope == "global":
        fp = f"{ws}/Project/_global.erd"
    elif scope == "system":
        fp = f"{ws}/Project/_system.erd"
    elif scope == "project":
        if not project:
            raise ToolError("scope=project 需要提供 project（工程名）")
        fp = f"{ws}/Project/{project}.er/prjglobal.erd"
    else:
        raise ToolError("scope 只能是 program / global / system / project")
    res = _call_api("GetFileContext", {"isRemote": False, "isRefresh": False, "msg": {"filePath": fp}})
    msg = res.get("msg") if isinstance(res.get("msg"), dict) else {}
    variables = msg.get("Variables") or []
    if res.get("err") and not variables:
        raise ToolError(f"读取 {fp} 失败: {json.dumps(res, ensure_ascii=False)[:300]}")
    return json.dumps({"scope": scope, "filePath": fp, "count": len(variables), "variables": variables}, ensure_ascii=False, indent=2)


@mcp.tool()
def compile_program(program: str = "", workspace: str = "", project: str = "", file_path: str = "", code: str = "", timeout_ms: int = DEFAULT_TIMEOUT_MS) -> str:
    """只编译不保存（EditorCompile，isCompileOnly=true），不写磁盘、不连接控制器、不下载。不传 code 时编译该程序当前编辑器文本；传 code 时编译给定文本（完整程序或去掉 Start:/End; 的程序体）。返回 ok 与 errors[{line,path,msg}]；line 为原程序 1 起的行号（若带 Start: 包裹则已加回 1 行，msg 里的“行N”是后端 0 起行号）。"""
    path = _resolve_program(program, workspace, project, file_path)
    if code:
        text, source = code, "argument"
    else:
        text, source = _read_program_text(path)
    ok, errors, res = _compile_check(path, text, timeout_ms)
    out = {
        "filePath": path,
        "source": source,
        "compileOnly": True,
        "ok": ok,
        "errorCount": len(errors),
        "errors": errors,
    }
    if not ok and not errors:
        out["raw"] = {k: v for k, v in res.items() if k != "uID"}
    return json.dumps(out, ensure_ascii=False, indent=2)


def _write_program_to_path(path: str, code: str, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict:
    """Caller must hold _WRITE_LOCK. Validate -> backup -> EditorCompile(save) -> restore on failure."""
    _require_erp_path(path)
    code = (code or "").replace("\r\n", "\n").replace("\r", "\n")
    if not code.strip():
        raise ToolError("code 不能为空")
    _body, _offset, has_env = _strip_envelope(code)
    if not has_env:
        raise ToolError("code 必须是完整程序：以 Start: 开头、以 End; 结尾（与 read_program 返回一致）")
    ws = path.split("/")[0]
    version, _ws_obj = _ws_version(ws)
    if not version:
        raise _legacy_version_error(ws)
    formatted = _format_program_code(code)
    ok, errors, _res = _compile_check(path, formatted, timeout_ms)
    if not ok:
        return {"filePath": path, "saved": False, "ok": False, "errorCount": len(errors), "errors": errors}
    rels = _program_rel_files(path)
    backup, existed = _backup_files(rels, "write")
    types = _cmd_types()
    payload = {
        "cmdType": types["EditorCompile"],
        "isCompileOnly": False,
        "filePath": path,
        "isNGC": False,
        "fileContext": formatted,
        "isBlockly": False,
        "isCurrent": False,
    }
    res = _call_raw(payload, timeout_ms)
    if res.get("err"):
        errors = _flatten_errors(res)
        _restore_files(backup, rels, existed)
        out = {
            "filePath": path,
            "saved": False,
            "ok": False,
            "errorCount": len(errors),
            "errors": errors,
            "backup": backup,
            "restored": True,
        }
        if not errors:
            out["raw"] = {k: v for k, v in res.items() if k != "uID"}
        return out
    disk = WORKSPACES_DIR / Path(*path.split("/"))
    return {
        "filePath": path,
        "saved": True,
        "ok": True,
        "errorCount": 0,
        "errors": [],
        "backup": backup,
        "bytes": disk.stat().st_size if disk.is_file() else None,
    }


@mcp.tool()
def write_program(program: str = "", workspace: str = "", project: str = "", file_path: str = "", code: str = "", timeout_ms: int = DEFAULT_TIMEOUT_MS) -> str:
    """保存程序（只改本地工程，不下载、不运行）。code 为完整程序文本（编辑器语法，Start: 开头、End; 结尾，与 read_program 返回一致）。流程：只编译校验 -> 备份 .erp/.erd/.mk/.source -> EditorCompile(isCompileOnly=false) 由 Editor 后端写盘（普通语法转成花括号 .erp）；保存失败自动恢复备份。返回 saved/ok/errors/backup。旧工作空间 currentVersion 为空时需先 set_workspace_version。仅支持普通 .erp 程序。"""
    with _WRITE_LOCK:
        path = _resolve_program(program, workspace, project, file_path)
        out = _write_program_to_path(path, code, timeout_ms)
        return json.dumps(out, ensure_ascii=False, indent=2)


@mcp.tool()
def create_program(workspace: str, project: str, name: str, code: str = "", group: str = "", timeout_ms: int = DEFAULT_TIMEOUT_MS) -> str:
    """在已有工程下新建程序（AddProgram）。code 可省略（建空程序 Start:...End;）；若提供则必须是完整程序（Start: 开头、End; 结尾），先校验再建并保存，校验/保存失败会回滚新建的程序。group 默认取 Editor 当前组（通常 G1）。仅支持普通 .erp 程序。"""
    with _WRITE_LOCK:
        ws = _norm_ws(workspace)
        project = (project or "").strip()
        name = (name or "").strip()
        if not ws or not project or not name:
            raise ToolError("workspace、project、name 都不能为空")
        if "/" in name or "\\" in name or any(c.isspace() for c in name):
            raise ToolError("name 不能包含斜杠或空白字符")
        if name.lower().endswith((".erp", ".erd", ".xml", ".jlt")):
            raise ToolError("name 只填程序名，不要带扩展名")
        version, ws_obj = _ws_version(ws)
        if "iER" in version or ws_obj.get("isBlockly"):
            raise ToolError("MVP 仅支持普通 ERV .erp 程序，不支持 NGC(iER) 或 Blockly 工作空间")
        projects = [p.get("pjName") for p in ws_obj.get("project") or []]
        if project not in projects:
            raise ToolError(f"工程 {project!r} 不存在；可选: {projects}")
        existing = [e for e in _iter_programs(ws, ws_obj) if e["project"] == project and e["program"] == name]
        if existing:
            raise ToolError(f"程序 {name!r} 已存在: {existing[0]['path']}")
        path = f"{ws}/Project/{project}.er/{name}.erp"
        formatted = None
        if code and code.strip():
            norm = code.replace("\r\n", "\n").replace("\r", "\n")
            _body, _offset, has_env = _strip_envelope(norm)
            if not has_env:
                raise ToolError("code 必须是完整程序：以 Start: 开头、以 End; 结尾（与 read_program 返回一致）")
            if not version:
                raise _legacy_version_error(ws)
            formatted = _format_program_code(norm)
            ok, errors, _res = _compile_check(path, formatted, timeout_ms)
            if not ok:
                return json.dumps({"created": False, "saved": False, "filePath": path, "ok": False, "errorCount": len(errors), "errors": errors}, ensure_ascii=False, indent=2)
        groups = [group.strip()] if group and group.strip() else None
        if groups is None:
            raw = _cdp_eval(
                "(function(){try{var a=window.getApp&&window.getApp();var s=a&&a.$store&&a.$store.state;"
                "var g=(s&&s.group_list)||[];return JSON.stringify(g.map(function(x){return x.group_name;}));}"
                "catch(e){return '[]';}})()"
            )
            try:
                gl = json.loads(raw) if raw else []
            except Exception:
                gl = []
            groups = [gl[0]] if gl else ["G1"]
        types = _cmd_types()
        if "AddProgram" not in types:
            raise ToolError("当前 Estun Editor 不支持 AddProgram")
        res = _call_raw(
            {"cmdType": types["AddProgram"], "msg": {"filePath": path[:-4], "groupList": groups, "currentVersion": version, "isBlockly": False}},
            timeout_ms,
        )
        if res.get("err"):
            raise ToolError(f"AddProgram 失败: {_res_err_text(res)}")
        out = {
            "created": True,
            "filePath": path,
            "groupList": groups,
            "version": version,
            "saved": False,
            "ok": True,
            "errorCount": 0,
            "errors": [],
        }
        if formatted is not None:
            w = _write_program_to_path(path, formatted, timeout_ms)
            out.update({
                "saved": w.get("saved", False),
                "ok": w.get("ok", False),
                "errorCount": w.get("errorCount", 0),
                "errors": w.get("errors", []),
                "backup": w.get("backup"),
            })
            if not w.get("saved"):
                try:
                    _call_raw({"cmdType": types["DeleteProgram"], "msg": {"filePath": path[:-4]}}, timeout_ms)
                    out["created"] = False
                    out["rolledBack"] = True
                except Exception:
                    out["rolledBack"] = False
        return json.dumps(out, ensure_ascii=False, indent=2)


@mcp.tool()
def delete_program(program: str = "", workspace: str = "", project: str = "", file_path: str = "") -> str:
    """删除程序（DeleteProgram）。删除前先把该程序的 .erp/.erd/.mk/.source 备份到备份目录。仅支持普通 .erp 程序；不检查其它程序是否 CALL 它。"""
    with _WRITE_LOCK:
        path = _resolve_program(program, workspace, project, file_path)
        _require_erp_path(path)
        rels = _program_rel_files(path)
        backup, existed = _backup_files(rels, "delete")
        types = _cmd_types()
        if "DeleteProgram" not in types:
            raise ToolError("当前 Estun Editor 不支持 DeleteProgram")
        res = _call_raw({"cmdType": types["DeleteProgram"], "msg": {"filePath": path[:-4]}}, DEFAULT_TIMEOUT_MS)
        if res.get("err"):
            _restore_files(backup, rels, existed)
            raise ToolError(f"DeleteProgram 失败: {_res_err_text(res)}")
        dead = time.time() + 1.5
        while time.time() < dead and (WORKSPACES_DIR / Path(*path.split("/"))).exists():
            time.sleep(0.05)
        removed = [r for r in rels if not (WORKSPACES_DIR / Path(*r.split("/"))).exists()]
        if (WORKSPACES_DIR / Path(*path.split("/"))).exists():
            raise ToolError(f"DeleteProgram 返回成功但文件仍存在: {path}")
        return json.dumps({"deleted": True, "filePath": path, "backup": backup, "removedFiles": removed}, ensure_ascii=False, indent=2)


@mcp.tool()
def add_var(var: dict, scope: str = "program", workspace: str = "", program: str = "", project: str = "") -> str:
    """新增变量（AddVar），写前备份对应 .erd。scope=program（程序局部 <prog>.erd，需 program）/ project（prjglobal.erd，需 project）/ global（_global.erd）；system 只读。var 为后端变量对象，例如 INT：{"name":"MyInt","type":0,"class":1,"value":{"value":0,"saveflag":false},"note":""}；数组 value 形如 {"count":N,"value":[...]}；DI：type=16,class=3,value={"port":p,"value":0,"riseSts":false,"downSts":false}。type 码：0 INT,1 REAL,2 BOOL,3 STRING,5 INT数组,6 REAL数组,7 APOS,9 CPOS,12 TOOL,13 USER,14 SPEED,15 ZONE,16 DI,17 DO,18 AI,19 AO,31 PAYLOAD。"""
    with _WRITE_LOCK:
        if not isinstance(var, dict) or not var.get("name"):
            raise ToolError("var 必须是含 name 的 JSON 对象")
        erd = _var_erd_path(scope, workspace, program, project)
        _get_workspace(erd.split("/")[0])
        backup, existed = _backup_files([erd], "add_var")
        types = _cmd_types()
        if "AddVar" not in types:
            raise ToolError("当前 Estun Editor 不支持 AddVar")
        res = _call_raw(
            {"cmdType": types["AddVar"], "msg": {"filePath": erd, "var": var}, "isCurrent": False, "isFunction": False, "isRemote": False, "functionName": ""},
            DEFAULT_TIMEOUT_MS,
        )
        if res.get("err"):
            _restore_files(backup, [erd], existed)
            raise ToolError(f"AddVar 失败: {_res_err_text(res)}")
        return json.dumps({"ok": True, "filePath": erd, "varName": res.get("varName") or var.get("name"), "backup": backup}, ensure_ascii=False, indent=2)


@mcp.tool()
def modify_var(var_name: str, var: dict, scope: str = "program", workspace: str = "", program: str = "", project: str = "") -> str:
    """修改变量（ModifyVar）。var_name 为已有变量名；var 为要覆盖的字段，如 {"value":{"value":9,"saveflag":false},"note":"新注释"}（可改 type/class/value/note/akaName；未给字段保持原值）。scope 同 add_var（program/project/global）。写前备份 .erd。"""
    with _WRITE_LOCK:
        var_name = (var_name or "").strip()
        if not var_name:
            raise ToolError("var_name 不能为空")
        if not isinstance(var, dict):
            raise ToolError("var 必须是 JSON 对象")
        erd = _var_erd_path(scope, workspace, program, project)
        existing = _find_var(erd, var_name)
        if not existing:
            raise ToolError(f"变量 {var_name!r} 不在 {erd} 中（先用 read_vars 查看变量名与所在 scope）")
        merged = _clean_var(existing)
        for k in ("akaName", "class", "note", "type", "value"):
            if k in var:
                merged[k] = var[k]
        merged["name"] = var_name
        backup, existed = _backup_files([erd], "modify_var")
        types = _cmd_types()
        if "ModifyVar" not in types:
            raise ToolError("当前 Estun Editor 不支持 ModifyVar")
        res = _call_raw(
            {"cmdType": types["ModifyVar"], "msg": {"filePath": erd, "var": merged, "varName": var_name}, "isCurrent": False, "isFunction": False, "isRemote": False, "functionName": ""},
            DEFAULT_TIMEOUT_MS,
        )
        if res.get("err"):
            _restore_files(backup, [erd], existed)
            raise ToolError(f"ModifyVar 失败: {_res_err_text(res)}")
        return json.dumps({"ok": True, "filePath": erd, "varName": var_name, "var": merged, "backup": backup}, ensure_ascii=False, indent=2)


@mcp.tool()
def delete_var(var_name: str, scope: str = "program", workspace: str = "", program: str = "", project: str = "") -> str:
    """删除变量（DeleteVar）。var_name 为已有变量名；scope 同 add_var（program/project/global，system 只读）。写前备份 .erd。后端未阻止删除被程序引用的变量，删除前请自行用 grep_project 检查引用。"""
    with _WRITE_LOCK:
        var_name = (var_name or "").strip()
        if not var_name:
            raise ToolError("var_name 不能为空")
        erd = _var_erd_path(scope, workspace, program, project)
        existing = _find_var(erd, var_name)
        if not existing:
            raise ToolError(f"变量 {var_name!r} 不在 {erd} 中（先用 read_vars 查看变量名与所在 scope）")
        backup, existed = _backup_files([erd], "delete_var")
        types = _cmd_types()
        if "DeleteVar" not in types:
            raise ToolError("当前 Estun Editor 不支持 DeleteVar")
        var = _clean_var(existing)
        res = _call_raw(
            {"cmdType": types["DeleteVar"], "msg": {"filePath": erd, "varName": var_name, "var": var}, "isCurrent": False, "isFunction": False, "isRemote": False, "functionName": ""},
            DEFAULT_TIMEOUT_MS,
        )
        if res.get("err"):
            _restore_files(backup, [erd], existed)
            raise ToolError(f"DeleteVar 失败: {_res_err_text(res)}")
        return json.dumps({"ok": True, "deleted": var_name, "filePath": erd, "backup": backup}, ensure_ascii=False, indent=2)


@mcp.tool()
def set_workspace_version(workspace: str, version_type: str, version_num: str, craft_type: str) -> str:
    """设置/升级工作空间版本（ModifyWorkspaceVersion）。旧工作空间 currentVersion 为空时，Editor 后端无法保存程序；设置后可保存。示例：version_type='ER', version_num='V1.36', craft_type='Pallet' → ERV1.36_Pallet（可选值由 GetWorkspaceVersionList 校验，如 ER V1.33..V1.36、iER V3.01..V3.05）。会修改 <workspace>.ers（已备份）。"""
    with _WRITE_LOCK:
        ws = _norm_ws(workspace)
        if not ws:
            raise ToolError("workspace 不能为空")
        vl = _call_api("GetWorkspaceVersionList", timeout_ms=8000)
        msg = vl.get("msg") if isinstance(vl.get("msg"), dict) else {}
        if version_type not in msg:
            raise ToolError(f"version_type 无效，可选: {list(msg)}")
        if version_num not in msg[version_type]:
            raise ToolError(f"version_num 无效，可选: {list(msg[version_type])}")
        crafts = msg[version_type][version_num] or []
        if craft_type not in crafts:
            raise ToolError(f"craft_type 无效，可选: {crafts}")
        old_version, _ws_obj = _ws_version(ws)
        ers_rel = f"{ws}/{ws}.ers"
        backup, existed = _backup_files([ers_rel], "set_ws_version")
        types = _cmd_types()
        if "ModifyWorkspaceVersion" not in types:
            raise ToolError("当前 Estun Editor 不支持 ModifyWorkspaceVersion")
        res = _call_raw(
            {"cmdType": types["ModifyWorkspaceVersion"], "workspaceName": ws, "msg": {"versionType": version_type, "versionNum": version_num, "craftType": craft_type}},
            DEFAULT_TIMEOUT_MS,
        )
        if res.get("err"):
            _restore_files(backup, [ers_rel], existed)
            raise ToolError(f"ModifyWorkspaceVersion 失败: {_res_err_text(res)}")
        new_version, _ = _ws_version(ws)
        return json.dumps(
            {"ok": True, "workspace": ws, "oldVersion": old_version, "currentVersion": new_version, "versionType": version_type, "versionNum": version_num, "craftType": craft_type, "backup": backup},
            ensure_ascii=False,
            indent=2,
        )


def _instruction_pack_path(pack: str) -> Path:
    pack = (pack or "").strip()
    if not pack:
        version = ""
        try:
            href = _cdp_eval("location.href")
            version = (parse_qs(urlparse(href or "").query).get("currentVersion") or [""])[0]
        except ToolError:
            pass
        if version and (CONFIG_DIR / f"instruction_{version}.json").is_file():
            return CONFIG_DIR / f"instruction_{version}.json"
        pack = "iERV3.04_BASIC"
    name = pack if pack.startswith("instruction_") and pack.endswith(".json") else f"instruction_{pack}.json"
    cand = CONFIG_DIR / name
    if not cand.is_file():
        alt = CONFIG_DIR / pack
        if alt.is_file():
            return alt
        raise ToolError(f"找不到指令包 {pack}（目录 {CONFIG_DIR}）")
    return cand


def _normalize_instructions(data) -> list:
    out = []
    if isinstance(data, list):
        for cat in data:
            if not isinstance(cat, dict):
                continue
            for it in cat.get("list") or []:
                if not isinstance(it, dict):
                    continue
                out.append({
                    "name": it.get("name") or it.get("type") or "",
                    "category": cat.get("en") or cat.get("cn") or "",
                    "categoryCN": cat.get("cn") or "",
                    "cn": it.get("cn") or it.get("CH") or "",
                    "en": it.get("en") or it.get("EN") or "",
                    "detail": it.get("detail") or it.get("desc") or "",
                    "returns": it.get("return_type"),
                    "params": [{
                        "name": p.get("name"),
                        "type": p.get("type") or p.get("dataType"),
                        "required": p.get("required"),
                        "cn": p.get("cn") or p.get("CH"),
                        "en": p.get("en") or p.get("EN"),
                        "init": p.get("init"),
                        "enum": p.get("enum"),
                    } for p in (it.get("param") or []) if isinstance(p, dict)],
                })
    elif isinstance(data, dict):
        for it in data.get("instruction") or []:
            if not isinstance(it, dict):
                continue
            params = []
            for key in sorted(k for k in it if re.fullmatch(r"args\d+", k)):
                for p in it.get(key) or []:
                    if isinstance(p, dict):
                        params.append({
                            "name": p.get("name"),
                            "type": p.get("dataType") or p.get("type"),
                            "required": p.get("required"),
                            "cn": p.get("CH"),
                            "en": p.get("EN"),
                            "init": p.get("init"),
                            "enum": p.get("enum"),
                        })
            out.append({
                "name": it.get("type") or "",
                "category": it.get("category") or "",
                "categoryCN": "",
                "cn": it.get("CH") or "",
                "en": it.get("EN") or "",
                "detail": it.get("detail") or it.get("desc") or "",
                "returns": it.get("return_type"),
                "params": params,
            })
    return out


@mcp.tool()
def instruction_lookup(query: str = "", name: str = "", pack: str = "", limit: int = 20) -> str:
    """查询 Estun 指令/函数说明。name 精确查指令名（不区分大小写，返回参数详情）；query 按名称/中英文说明模糊搜；pack 默认取当前 Editor 版本对应的 instruction_<pack>.json（如 iERV3.04_BASIC），也可指定 ERV1.36_BASIC 等。query 和 name 都不填时返回指令分类清单。"""
    path = _instruction_pack_path(pack)
    items = _normalize_instructions(json.loads(path.read_text(encoding="utf-8")))
    src = path.name
    if name:
        key = name.strip().lower()
        hits = [i for i in items if (i["name"] or "").lower() == key]
        if not hits:
            hits = [i for i in items if key in (i["name"] or "").lower()][:10]
        if not hits:
            raise ToolError(f"{src} 里没有指令 {name!r}；可用 query 模糊搜，或换 pack")
        return json.dumps({"pack": src, "matches": hits[:10]}, ensure_ascii=False, indent=2)
    q = (query or "").strip().lower()
    if not q:
        by_cat = {}
        for i in items:
            by_cat.setdefault(i["category"] or "other", []).append(i["name"])
        return json.dumps({"pack": src, "count": len(items), "categories": {k: sorted(set(v)) for k, v in by_cat.items()}}, ensure_ascii=False, indent=2)
    hits = []
    for i in items:
        hay = " ".join(str(i.get(k) or "") for k in ("name", "cn", "en", "detail", "category", "categoryCN")).lower()
        if q in hay:
            hits.append(i)
    if not hits:
        return json.dumps({"pack": src, "query": query, "matches": [], "hint": "当前指令包没有匹配；可换 pack（如 ERV1.36_BASIC）"}, ensure_ascii=False)
    limit = max(1, min(int(limit), 100))
    compact = [{
        "name": i["name"],
        "category": i["category"],
        "cn": i["cn"],
        "en": i["en"],
        "detail": i["detail"],
        "paramCount": len(i["params"]),
        "required": [p["name"] for p in i["params"] if p.get("required")],
    } for i in hits[:limit]]
    return json.dumps({"pack": src, "total": len(hits), "matches": compact}, ensure_ascii=False, indent=2)


@mcp.tool()
def grep_project(pattern: str, workspace: str = "", regex: bool = False, ignore_case: bool = True, include: str = "", max_results: int = 100) -> str:
    """离线搜索工作空间项目文件（不需要 Editor 运行；UTF-8/GBK 自动解码）。workspace 不填搜全部；include 为文件名通配符（如 *.erp）；regex=true 按正则匹配。返回 [{file, line, text}]。"""
    if not pattern:
        raise ToolError("pattern 不能为空")
    flags = re.IGNORECASE if ignore_case else 0
    try:
        needle = re.compile(pattern if regex else re.escape(pattern), flags)
    except re.error as exc:
        raise ToolError(f"正则不合法: {exc}")
    if workspace:
        root = Path(workspace)
        if not root.is_absolute():
            root = WORKSPACES_DIR / workspace
        roots = [root]
    else:
        roots = [d for d in sorted(WORKSPACES_DIR.iterdir()) if d.is_dir()] if WORKSPACES_DIR.is_dir() else []
    if not roots:
        raise ToolError(f"工作空间目录不存在: {WORKSPACES_DIR}")
    max_results = max(1, min(int(max_results), 1000))
    matches = []
    truncated = False
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in TEXT_EXTS:
                continue
            if include and not fnmatch.fnmatch(path.name, include):
                continue
            try:
                if path.stat().st_size > 2_000_000:
                    continue
                text = _read_text_file(path)
            except OSError:
                continue
            try:
                rel = path.relative_to(WORKSPACES_DIR).as_posix()
            except ValueError:
                rel = str(path)
            for no, line in enumerate(text.splitlines(), 1):
                if needle.search(line):
                    if len(matches) >= max_results:
                        truncated = True
                        break
                    matches.append({"file": rel, "line": no, "text": line.strip()[:400]})
            if truncated:
                break
        if truncated:
            break
    return json.dumps({"pattern": pattern, "count": len(matches), "truncated": truncated, "matches": matches}, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run()
