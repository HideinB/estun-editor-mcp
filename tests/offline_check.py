# -*- coding: utf-8 -*-
"""Self-check for estun-editor MCP.  python -X utf8 tests\\offline_check.py [--live]

Without --live: pure offline unit checks (no Editor needed).
With --live: also runs against the running EstunEditor using a temporary workspace copy
             (mcp_lab_test) that is deleted afterwards; user workspaces are not modified.
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "server"))
import estun_editor_mcp as m  # noqa: E402

EXPECTED_TOOLS = {
    "estun_status", "list_workspaces", "list_programs", "read_program", "read_vars", "compile_program",
    "instruction_lookup", "grep_project",
    "write_program", "create_program", "delete_program",
    "add_var", "modify_var", "delete_var", "set_workspace_version",
}
# Real-machine / IO / motion operations must never be exposed by this offline server.
FORBIDDEN = ("download", "run_machine", "connect", "jog", "set_io", "upload", "move_", "start_machine")


def check_toolset():
    names = {t.name for t in m.mcp._tool_manager.list_tools()}
    assert names == EXPECTED_TOOLS, f"tool set mismatch: {names ^ EXPECTED_TOOLS}"
    for n in names:
        for bad in FORBIDDEN:
            assert bad not in n, f"forbidden-looking tool exposed: {n}"
    print("[ok] tool set:", ", ".join(sorted(names)))


def check_format_and_envelope():
    body, off, has_env = m._strip_envelope("Start:\nWait(50)\nEnd;")
    assert (body, off, has_env) == ("Wait(50)", 1, True)
    body, off, has_env = m._strip_envelope("CALL x\nWait(50)")
    assert (body, off, has_env) == ("CALL x\nWait(50)", 0, False)
    fmt = m._format_program_code('Start:\nIF(x) THEN\n  WaitCondition("IF(x)",0)  \nENDIF\nEnd;')
    assert "IF (x) THEN" in fmt, fmt
    assert 'WaitCondition("IF(x)",0)' in fmt, fmt  # string literal untouched
    assert "\n  WaitCondition" in fmt, fmt  # leading indentation preserved
    assert "\n\n" not in fmt and fmt.endswith("\n"), fmt
    print("[ok] envelope strip + minimal formatter (string-aware)")


def check_flatten_errors():
    res = {"err": 1, "errMsg": [{"errors": [{"errLine": 2, "errPath": "p", "msg": "bad"}]}, {"errLine": 5, "errPath": "p", "msg": "bad2"}]}
    errs = m._flatten_errors(res, line_offset=1)
    assert [e["line"] for e in errs] == [3, 6], errs
    assert errs[0]["msg"] == "bad"
    print("[ok] compile error flattening + line offset")


def check_backup_restore():
    tmp = Path(tempfile.mkdtemp(prefix="estun_bak_"))
    ws_root = tmp / "Workspaces"
    bak_root = tmp / "backups"
    proj = ws_root / "ws1" / "Project" / "p.er"
    proj.mkdir(parents=True)
    (proj / "main.erp").write_text("Start:\nEnd;\n", encoding="utf-8")
    old_ws, old_bak = m.WORKSPACES_DIR, m.BACKUP_DIR
    m.WORKSPACES_DIR, m.BACKUP_DIR = ws_root, bak_root
    try:
        rels = m._program_rel_files("ws1/Project/p.er/main.erp")
        backup, existed = m._backup_files(rels, "test")
        assert "ws1/Project/p.er/main.erp" in existed
        (proj / "main.erp").write_text("broken", encoding="utf-8")
        (proj / "main.source").write_text("new file", encoding="utf-8")
        m._restore_files(backup, rels, existed)
        assert (proj / "main.erp").read_text(encoding="utf-8") == "Start:\nEnd;\n"
        assert not (proj / "main.source").exists()
    finally:
        m.WORKSPACES_DIR, m.BACKUP_DIR = old_ws, old_bak
        shutil.rmtree(tmp, ignore_errors=True)
    print("[ok] backup / restore (restore old file, remove newly created file)")


def check_instruction_normalize():
    ier = [{"cn": "运动", "en": "Movement", "list": [{"name": "MovL", "return_type": None, "cn": "直线", "en": "Linear", "param": [{"name": "P", "type": "CPOS", "required": True}]}]}]
    erv = {"instruction": [{"type": "WaitDI", "category": "IO", "CH": "等待DI", "EN": "Wait DIn", "detail": "d", "args0": [{"name": "IO", "dataType": "DI", "required": True, "CH": "端口"}], "args1": [{"name": "Val", "dataType": "INT"}]}]}
    a = m._normalize_instructions(ier)
    b = m._normalize_instructions(erv)
    assert a[0]["name"] == "MovL" and a[0]["params"][0]["name"] == "P" and a[0]["params"][0]["required"] is True
    assert b[0]["name"] == "WaitDI" and [p["name"] for p in b[0]["params"]] == ["IO", "Val"]
    print("[ok] instruction normalizer (iER list + ERV dict)")


def check_instruction_lookup_fixture():
    tmp = Path(tempfile.mkdtemp(prefix="estun_mcp_"))
    cfg = tmp / "config"
    cfg.mkdir()
    (cfg / "instruction_TEST_BASIC.json").write_text(json.dumps([{"cn": "运动", "en": "Movement", "list": [{"name": "MovL", "cn": "直线运动", "en": "Linear move", "param": [{"name": "P", "type": "CPOS", "required": True}]}]}], ensure_ascii=False), encoding="utf-8")
    old = m.CONFIG_DIR
    m.CONFIG_DIR = cfg
    try:
        r = json.loads(m.instruction_lookup(name="movl", pack="TEST_BASIC"))
        assert r["matches"][0]["name"] == "MovL"
        r = json.loads(m.instruction_lookup(query="直线", pack="TEST_BASIC"))
        assert r["total"] == 1 and r["matches"][0]["name"] == "MovL"
        r = json.loads(m.instruction_lookup(pack="TEST_BASIC"))
        assert r["count"] == 1
    finally:
        m.CONFIG_DIR = old
        shutil.rmtree(tmp, ignore_errors=True)
    print("[ok] instruction_lookup (exact / fuzzy / category list)")


def check_grep_fixture():
    tmp = Path(tempfile.mkdtemp(prefix="estun_grep_"))
    ws = tmp / "demo" / "Project" / "demo.er"
    ws.mkdir(parents=True)
    (ws / "main.erp").write_text("Start:\nCALL init\n//调用初始化\nEnd;\n", encoding="utf-8")
    (ws / "gbk.erd").write_bytes("note=“抓取信号”\n".encode("gbk", "replace"))
    old = m.WORKSPACES_DIR
    m.WORKSPACES_DIR = tmp
    try:
        r = json.loads(m.grep_project("init"))
        assert r["count"] == 1 and r["matches"][0]["file"] == "demo/Project/demo.er/main.erp" and r["matches"][0]["line"] == 2
        r = json.loads(m.grep_project("CALL \\w+", regex=True, include="*.erp"))
        assert r["count"] == 1
        r = json.loads(m.grep_project("x^", regex=False))
        assert r["count"] == 0
        try:
            m.grep_project("(", regex=True)
            raise AssertionError("bad regex should raise")
        except m.ToolError:
            pass
    finally:
        m.WORKSPACES_DIR = old
        shutil.rmtree(tmp, ignore_errors=True)
    print("[ok] grep_project (literal / regex / include / GBK file)")


def _pick_live_source():
    """Pick an ERV (.erp) workspace/program for live tests. Override with env vars:
    ESTUN_MCP_LIVE_WORKSPACE / ESTUN_MCP_LIVE_PROJECT / ESTUN_MCP_LIVE_PROGRAM."""
    env_ws = os.environ.get("ESTUN_MCP_LIVE_WORKSPACE", "").strip()
    env_proj = os.environ.get("ESTUN_MCP_LIVE_PROJECT", "").strip()
    env_prog = os.environ.get("ESTUN_MCP_LIVE_PROGRAM", "").strip()
    infos = json.loads(m.list_workspaces(include_programs=True))
    for item in infos:
        ws = item["workspace"]
        if env_ws and ws != m._norm_ws(env_ws):
            continue
        if item.get("isNGC") or item.get("isBlockly"):
            continue
        progs = [p for p in item.get("programs") or [] if not p.get("isNGC") and not p.get("isBlockly")]
        if not progs:
            continue
        projects = sorted({p["project"] for p in progs})
        proj = env_proj if env_proj in projects else ("stow" if "stow" in projects else projects[0])
        cand = [p for p in progs if p["project"] == proj]
        names = [p["program"] for p in cand]
        prog = env_prog if env_prog in names else ("main" if "main" in names else names[0])
        entry = next(p for p in cand if p["program"] == prog)
        return ws, proj, prog, entry["path"]
    return None


def check_live_reads():
    st = json.loads(m.estun_status())
    assert st["editor"] == "running" and st["qt_bridge"] and st["cmd_types"] > 100, st
    print("[live] status:", st["version"], "cmd_types:", st["cmd_types"])
    target = _pick_live_source()
    if not target:
        print("[live] no ERV .erp workspace found, live read checks skipped")
        return
    ws, proj, prog, path = target
    print("[live] target:", ws, "/", proj, "/", prog)
    progs = json.loads(m.list_programs(ws))
    paths = [p["path"] for p in progs]
    assert path in paths, paths
    print("[live] programs:", len(progs))
    rp = json.loads(m.read_program(prog, workspace=ws, project=proj))
    assert rp["source"] == "editor" and "Start:" in rp["content"], rp["source"]
    print("[live] read_program", prog + ":", rp["chars"], "chars from", rp["source"])
    rv = json.loads(m.read_vars(workspace=ws, program=prog, project=proj))
    assert rv["count"] > 0, rv
    print("[live] read_vars program:", rv["count"])
    gv = json.loads(m.read_vars(workspace=ws, scope="global"))
    assert gv["count"] > 0, gv
    print("[live] read_vars global:", gv["count"])
    ok = json.loads(m.compile_program(file_path=path))
    assert ok["ok"] is True and ok["errorCount"] == 0, ok
    print("[live] compile_program(valid): ok")
    bad = json.loads(m.compile_program(file_path=path, code="Start:\nCALL $$$ ;;;\nEnd;"))
    assert bad["ok"] is False and bad["errors"], bad
    assert bad["errors"][0]["line"] == 2, bad["errors"]
    print("[live] compile_program(bad):", bad["errorCount"], "errors, first line", bad["errors"][0]["line"])


def check_live_writes():
    target = _pick_live_source()
    if not target:
        print("[live] no ERV .erp workspace found, live write checks skipped")
        return
    src_ws, proj, _prog, _path = target
    lab_name = "mcp_lab_test"
    lab = m.WORKSPACES_DIR / lab_name
    if lab.exists():
        shutil.rmtree(lab)
    old_bak = m.BACKUP_DIR
    tmp_bak = Path(tempfile.mkdtemp(prefix="estun_live_bak_"))
    m.BACKUP_DIR = tmp_bak
    try:
        shutil.copytree(m.WORKSPACES_DIR / src_ws, lab)
        for f in list(lab.glob("*.ers")):
            f.unlink()
        (lab / f"{lab_name}.ers").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n<Project name="mcp_lab_test">\n    <BasicInfo id="0" createtime="2026-12-17 11:00:00" Bricks_DIST_VERSION=""/>\n</Project>\n',
            encoding="utf-8",
        )
        pdir = lab / "Project" / f"{proj}.er"
        erps = sorted(p.stem for p in pdir.glob("*.erp"))
        assert erps, f"no .erp programs under {pdir}"
        # legacy workspace -> save must fail with a clear hint
        main_path = f"{lab_name}/Project/{proj}.er/{erps[0]}.erp"
        try:
            m.write_program(file_path=main_path, code="Start:\nWait(50)\nEnd;")
            raise AssertionError("legacy workspace write should raise")
        except m.ToolError as exc:
            assert "set_workspace_version" in str(exc)
        print("[live] legacy workspace write refused with hint")

        sv = json.loads(m.set_workspace_version(lab_name, "ER", "V1.36", "Pallet"))
        assert sv["currentVersion"] == "ERV1.36_Pallet" and sv["oldVersion"] == "", sv
        print("[live] set_workspace_version ->", sv["currentVersion"])

        # pick a program that compiles cleanly in the baseline copy
        writable = None
        for name in (["main"] if "main" in erps else []) + [n for n in erps if n != "main"]:
            p = f"{lab_name}/Project/{proj}.er/{name}.erp"
            if json.loads(m.compile_program(file_path=p))["ok"]:
                writable = name
                break
        assert writable, "no compilable program to test write_program"
        main_path = f"{lab_name}/Project/{proj}.er/{writable}.erp"
        orig = json.loads(m.read_program(file_path=main_path))["content"]
        body, _off, has_env = m._strip_envelope(orig)
        new_code = (orig.replace("Start:", "Start:\n// mcp write test", 1) if has_env
                    else "Start:\n// mcp write test\n" + body.strip() + "\nEnd;")
        w = json.loads(m.write_program(file_path=main_path, code=new_code))
        assert w["saved"] is True and w["ok"] is True, w
        disk_erp = (pdir / f"{writable}.erp").read_bytes().decode("utf-8", "replace")
        assert "mcp write test" in disk_erp, disk_erp[:200]
        assert Path(w["backup"]).is_dir()
        print("[live] write_program saved -> .erp rewritten by Editor, backup ok")

        # compile error must not save or modify the program
        before = (pdir / f"{writable}.erp").read_bytes()
        badw = json.loads(m.write_program(file_path=main_path, code="Start:\nCALL $$$ ;;;\nEnd;"))
        assert badw["saved"] is False and badw["errors"], badw
        assert (pdir / f"{writable}.erp").read_bytes() == before
        print("[live] write_program(bad) rejected without touching disk")

        # create with code
        c = json.loads(m.create_program(lab_name, proj, "mcpNewProg", code="Start:\n// new prog\nWait(50)\nEnd;"))
        assert c["created"] and c["saved"] and c["ok"], c
        new_erp = (pdir / "mcpNewProg.erp").read_bytes().decode("utf-8", "replace")
        assert "Wait{T=50}" in new_erp, new_erp
        print("[live] create_program with code saved")

        # create with bad code -> nothing left behind
        cb = json.loads(m.create_program(lab_name, proj, "mcpBadProg", code="Start:\nCALL $$$ ;;;\nEnd;"))
        assert cb["created"] is False and cb["errors"], cb
        assert not (pdir / "mcpBadProg.erp").exists()
        print("[live] create_program(bad) rejected, no file left")

        # variable CRUD (program + global)
        a = json.loads(m.add_var({"name": "MCP_INT", "type": 0, "class": 1, "value": {"value": 7, "saveflag": False}, "note": "mcp test"}, scope="program", workspace=lab_name, program="mcpNewProg"))
        assert a["ok"], a
        mv = json.loads(m.modify_var("MCP_INT", {"value": {"value": 9, "saveflag": False}, "note": "mcp test2"}, scope="program", workspace=lab_name, program="mcpNewProg"))
        assert mv["ok"] and mv["var"]["value"]["value"] == 9, mv
        vars_now = json.loads(m.read_vars(workspace=lab_name, program="mcpNewProg"))["variables"]
        hit = [v for v in vars_now if v["name"] == "MCP_INT"]
        assert hit and hit[0]["value"]["value"] == 9 and hit[0]["note"] == "mcp test2", hit
        d = json.loads(m.delete_var("MCP_INT", scope="program", workspace=lab_name, program="mcpNewProg"))
        assert d["ok"], d
        vars_now = json.loads(m.read_vars(workspace=lab_name, program="mcpNewProg"))["variables"]
        assert not any(v["name"] == "MCP_INT" for v in vars_now)
        print("[live] add_var / modify_var / delete_var (program)")

        ag = json.loads(m.add_var({"name": "MCP_G", "type": 0, "class": 1, "value": {"value": 3, "saveflag": False}, "note": "g"}, scope="global", workspace=lab_name))
        assert ag["ok"], ag
        dg = json.loads(m.delete_var("MCP_G", scope="global", workspace=lab_name))
        assert dg["ok"], dg
        print("[live] add_var / delete_var (global)")

        # delete program
        dp = json.loads(m.delete_program(program="mcpNewProg", workspace=lab_name, project=proj))
        assert dp["deleted"] and not (pdir / "mcpNewProg.erp").exists(), dp
        print("[live] delete_program ok")
    finally:
        m.BACKUP_DIR = old_bak
        shutil.rmtree(tmp_bak, ignore_errors=True)
        if lab.exists():
            shutil.rmtree(lab, ignore_errors=True)
        try:
            m._get_workspace(src_ws)  # leave backend context on the original workspace
        except Exception:
            pass


if __name__ == "__main__":
    check_toolset()
    check_format_and_envelope()
    check_flatten_errors()
    check_backup_restore()
    check_instruction_normalize()
    check_instruction_lookup_fixture()
    check_grep_fixture()
    if "--live" in sys.argv:
        check_live_reads()
        check_live_writes()
    print("ALL OK")
