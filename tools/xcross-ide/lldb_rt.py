import base64
import io
import json
import sys

import lldb


def _text(v):
    if v is None:
        return ""
    return str(v)


def _val_summary(v):
    try:
        s = v.GetSummary()
    except Exception:
        s = None
    if s:
        return str(s)
    try:
        val = v.GetValue()
    except Exception:
        val = None
    if val is not None:
        return str(val)
    return ""


def _build_node(v, ref, max_depth, depth=0):
    summary = _val_summary(v)
    name = ""
    typ = ""
    nchild = 0
    try:
        name = _text(v.GetName())
    except Exception:
        pass
    try:
        typ = _text(v.GetTypeName())
    except Exception:
        pass
    try:
        nchild = int(v.GetNumChildren())
    except Exception:
        nchild = 0
    children = []
    if nchild > 0 and depth < max_depth:
        for i in range(min(nchild, 80)):
            try:
                ch = v.GetChildAtIndex(i)
                if ch is not None and ch.IsValid():
                    children.append(_build_node(ch, ref + "." + str(i), max_depth, depth + 1))
            except Exception:
                continue
    return {
        "name": name,
        "type": typ,
        "value": summary,
        "summary": summary,
        "ref": ref,
        "num_children": nchild,
        "children": children,
    }


def _file_of_frame(f):
    try:
        le = f.GetLineEntry()
        if not le or not le.IsValid():
            return "", 0
        fs = le.GetFileSpec()
        if not fs:
            return "", int(le.GetLine())
        fn = _text(fs.GetFilename())
        d = _text(fs.GetDirectory())
        if d and fn and not fn.startswith("/") and "/" not in fn[:2] and "\\" not in fn:
            full = d.rstrip("/\\") + "/" + fn
        elif d and fn and ("\\" in d or len(d) > 2):
            full = d.rstrip("/\\") + "/" + fn
        else:
            full = fn or d
        return full, int(le.GetLine())
    except Exception:
        return "", 0


def _frame_dict(f, idx, active):
    raw_file = ""
    line = 0
    try:
        raw_file, line = _file_of_frame(f)
    except Exception:
        pass
    func = ""
    addr = "0x0"
    module = ""
    try:
        func = _text(f.GetFunctionName() or f.GetSymbolName() or "<unknown>")
    except Exception:
        func = "<unknown>"
    try:
        addr = "0x%x" % int(f.GetPC())
    except Exception:
        pass
    try:
        mod = f.GetModule()
        if mod and mod.IsValid():
            fs = mod.GetFileSpec()
            if fs:
                module = _text(fs.GetFilename())
    except Exception:
        pass
    disp = raw_file.replace("\\", "/").split("/")[-1] if raw_file else ""
    return {
        "index": int(idx),
        "func": func,
        "file": raw_file,
        "line": int(line),
        "active": bool(active),
        "addr": addr,
        "module": module,
        "display_file": disp,
    }


def _empty_snap(state):
    return {
        "proc_state": state,
        "pid": 0,
        "selected_thread": 0,
        "stop_reason": "",
        "stop_id": 0,
        "threads": [],
        "frames": [],
        "variables": [],
        "registers": [],
    }


def _selected_frame(process):
    t = process.GetSelectedThread()
    if not t or not t.IsValid():
        if process.GetNumThreads() > 0:
            t = process.GetThreadAtIndex(0)
        else:
            return None, None
    f = t.GetSelectedFrame()
    if (not f or not f.IsValid()) and t.GetNumFrames() > 0:
        f = t.GetFrameAtIndex(0)
    return t, f


def _frame_vars(frame):
    if frame is None:
        return None
    try:
        return frame.GetVariables(True, True, False, True, lldb.eDynamicDontRunTarget)
    except Exception:
        return frame.GetVariables(True, True, False, True)


def _list_variables(frame):
    out = []
    if frame is None:
        return out
    try:
        vlist = _frame_vars(frame)
        if vlist is None:
            return out
    except Exception:
        return out
    n = int(vlist.GetSize())
    for i in range(min(n, 80)):
        try:
            v = vlist.GetValueAtIndex(i)
            if v is not None and v.IsValid():
                out.append(_build_node(v, str(i), 2, 0))
        except Exception:
            continue
    return out


def _list_registers(frame):
    out = []
    if frame is None:
        return out
    try:
        regs = frame.GetRegisters()
        if not regs or regs.GetSize() <= 0:
            return out
        rset = regs.GetValueAtIndex(0)
        if not rset or not rset.IsValid():
            return out
        n = int(rset.GetNumChildren())
        for k in range(min(n, 32)):
            reg = rset.GetChildAtIndex(k)
            if reg and reg.IsValid():
                val = _text(reg.GetValue()) or _val_summary(reg)
                out.append({"name": _text(reg.GetName()), "value": val})
    except Exception:
        pass
    return out


def _root_var_list():
    t_target = lldb.debugger.GetSelectedTarget()
    if not t_target or not t_target.IsValid():
        return None
    process = t_target.GetProcess()
    if not process or not process.IsValid():
        return None
    _t, frame = _selected_frame(process)
    if frame is None:
        return None
    return _frame_vars(frame)


def _op_snapshot(ctrl):
    target = lldb.debugger.GetSelectedTarget()
    if not target or not target.IsValid():
        return _empty_snap("no-target")
    process = target.GetProcess()
    if not process or not process.IsValid():
        return _empty_snap("no-process")
    try:
        proc_state = lldb.SBDebugger.StateAsCString(process.GetState())
    except Exception:
        proc_state = "unknown"
    pid = 0
    stop_id = 0
    try:
        pid = int(process.GetProcessID())
    except Exception:
        pass
    try:
        stop_id = int(process.GetStopID())
    except Exception:
        pass
    if pid == 4294967295:
        pid = 0

    sel_t, sel_f = _selected_frame(process)
    sel_tid = None
    if sel_t is not None and sel_t.IsValid():
        try:
            sel_tid = int(sel_t.GetThreadID())
        except Exception:
            sel_tid = None

    threads = []
    try:
        num_threads = int(process.GetNumThreads())
    except Exception:
        num_threads = 0
    for i in range(min(num_threads, 64)):
        try:
            t = process.GetThreadAtIndex(i)
            if not t or not t.IsValid():
                continue
            tid = int(t.GetThreadID())
            idx = int(t.GetIndexID())
            desc = _text(t.GetStopDescription(256)).strip()
            if not desc:
                sr = int(t.GetStopReason())
                if sr == int(lldb.eStopReasonBreakpoint):
                    desc = "breakpoint"
                elif sr == int(lldb.eStopReasonSignal):
                    desc = "signal"
                elif sr == int(lldb.eStopReasonPlanComplete):
                    desc = "step complete"
            detail = "tid=" + hex(tid) + (", stop reason = " + desc if desc else "")
            tframes = []
            nf = int(t.GetNumFrames())
            for j in range(min(nf, 25)):
                try:
                    fr = t.GetFrameAtIndex(j)
                    if fr and fr.IsValid():
                        fd = _frame_dict(fr, j, j == 0)
                        tframes.append({
                            "index": fd["index"],
                            "func": fd["func"],
                            "file": fd["file"],
                            "line": fd["line"],
                            "addr": fd["addr"],
                            "module": fd["module"],
                        })
                except Exception:
                    continue
            threads.append({
                "index": idx,
                "tid": hex(tid),
                "active": bool(sel_tid is not None and tid == sel_tid),
                "detail": detail,
                "name": detail,
                "stop_reason": desc,
                "frames": tframes,
            })
        except Exception:
            continue

    stop_reason = ""
    selected_thread = 0
    if sel_t is not None and sel_t.IsValid():
        try:
            selected_thread = int(sel_t.GetIndexID())
        except Exception:
            selected_thread = 0
        try:
            stop_reason = _text(sel_t.GetStopDescription(256)).strip()
        except Exception:
            stop_reason = ""
        if not stop_reason:
            try:
                sr = int(sel_t.GetStopReason())
                if sr == int(lldb.eStopReasonBreakpoint):
                    stop_reason = "breakpoint"
                elif sr == int(lldb.eStopReasonSignal):
                    stop_reason = "signal"
            except Exception:
                pass

    frames = []
    if sel_t is not None and sel_t.IsValid():
        nf = int(sel_t.GetNumFrames())
        for j in range(min(nf, 40)):
            try:
                fr = sel_t.GetFrameAtIndex(j)
                if fr and fr.IsValid():
                    frames.append(_frame_dict(fr, j, j == 0))
            except Exception:
                continue

    return {
        "proc_state": proc_state,
        "pid": pid,
        "selected_thread": selected_thread,
        "stop_reason": stop_reason,
        "stop_id": stop_id,
        "threads": threads,
        "frames": frames,
        "variables": _list_variables(sel_f),
        "registers": _list_registers(sel_f),
    }


def _op_expand(ctrl):
    ref = str((ctrl or {}).get("ref") or "")
    parts = [p for p in ref.split(".") if p != ""]
    if not parts:
        return {"children": [], "error": "empty ref"}
    try:
        vlist = _root_var_list()
        if vlist is None:
            return {"children": []}
        idx0 = int(parts[0])
        if idx0 < 0 or idx0 >= int(vlist.GetSize()):
            return {"children": []}
        v = vlist.GetValueAtIndex(idx0)
        if not v or not v.IsValid():
            return {"children": []}
        for p in parts[1:]:
            v = v.GetChildAtIndex(int(p))
            if not v or not v.IsValid():
                return {"children": []}
        n = int(v.GetNumChildren())
        children = []
        for i in range(min(n, 80)):
            ch = v.GetChildAtIndex(i)
            if ch and ch.IsValid():
                node = _build_node(ch, ref + "." + str(i), 0, 0)
                node["children"] = []
                children.append(node)
        return {"children": children}
    except Exception as exc:
        return {"children": [], "error": "%s: %s" % (type(exc).__name__, str(exc))}


def _op_eval(ctrl):
    exprs = (ctrl or {}).get("exprs") or []
    if isinstance(exprs, str):
        exprs = [exprs]
    target = lldb.debugger.GetSelectedTarget()
    frame = None
    if target and target.IsValid():
        process = target.GetProcess()
        if process and process.IsValid():
            _t, frame = _selected_frame(process)
    results = []
    for ex in exprs:
        ex_s = str(ex)
        if frame is None:
            results.append({"expr": ex_s, "error": "No selected frame", "name": ex_s, "type": "", "value": "", "summary": "", "ref": "", "num_children": 0, "children": []})
            continue
        try:
            val = frame.EvaluateExpression(ex_s)
            if val is None or val.GetError().Fail():
                msg = val.GetError().GetCString() if val is not None else "eval failed"
                results.append({"expr": ex_s, "error": _text(msg) or "eval failed", "name": ex_s, "type": "", "value": "", "summary": "", "ref": "", "num_children": 0, "children": []})
            else:
                node = _build_node(val, "e" + str(len(results)), 1, 0)
                node["expr"] = ex_s
                results.append(node)
        except Exception as exc:
            results.append({"expr": ex_s, "error": "%s: %s" % (type(exc).__name__, str(exc))})
    return {"results": results}


def _dispatch(op, ctrl):
    if op == "snapshot":
        return _op_snapshot(ctrl)
    if op == "expand":
        return _op_expand(ctrl)
    if op == "eval":
        return _op_eval(ctrl)
    return {"error": "unsupported op: " + str(op)}


def _run():
    op = globals().get("__XC_OP__", "")
    ctrl = globals().get("__XC_CTRL__", {})
    real_out = sys.stdout
    sys.stdout = io.StringIO()
    try:
        result = _dispatch(op, ctrl)
    except Exception as exc:
        result = {"error": "%s: %s" % (type(exc).__name__, str(exc))}
    finally:
        sys.stdout = real_out
    encoded = base64.b64encode(json.dumps(result, ensure_ascii=True).encode("utf-8")).decode("ascii")
    real_out.write("__XC_SNAP_" + encoded + "__END__\n")
    real_out.flush()


_run()
