#!/usr/bin/env python3
import argparse
import datetime
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time

BASE_DIR = os.path.expanduser('~/Library/XCrossSimAgent')
CAP_DIR = os.path.join(BASE_DIR, 'Captures')
ZIP_DIR = os.path.join(CAP_DIR, 'zips')
HISTORY_PATH = os.path.join(CAP_DIR, 'history.json')
DYLIB_PATH = os.path.join(BASE_DIR, 'XCCapHelper.dylib')


def log(msg):
    sys.stderr.write('[xc_gpu_capture] %s\n' % msg)
    sys.stderr.flush()


def run_cmd(args, timeout=15, env=None):
    p = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, env=env
    )
    try:
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out.decode('utf-8', 'replace'), err.decode('utf-8', 'replace'), False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            pass
        try:
            out, err = p.communicate(timeout=3)
        except Exception:
            out, err = b'', b''
        return -9, out.decode('utf-8', 'replace'), err.decode('utf-8', 'replace'), True


def xcrun_sim(args, timeout=20):
    return run_cmd(['/usr/bin/xcrun', 'simctl'] + args, timeout=timeout)


def info_path(bundle):
    safe = re.sub(r'[^A-Za-z0-9._-]', '_', bundle)
    return '/tmp/xc_gpu_helper_%s.json' % safe


def read_info(bundle):
    p = info_path(bundle)
    try:
        with open(p, 'r', encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict) and d.get('port') and d.get('pid'):
            return d
    except Exception:
        pass
    return None


def helper_rpc(port, req, timeout=10.0):
    s = socket.create_connection(('127.0.0.1', int(port)), timeout=timeout)
    s.settimeout(timeout)
    try:
        s.sendall((json.dumps(req) + '\n').encode('utf-8'))
        buf = b''
        while b'\n' not in buf:
            chunk = s.recv(65536)
            if not chunk:
                raise RuntimeError('helper closed connection')
            buf += chunk
        line = buf.split(b'\n', 1)[0]
        return json.loads(line.decode('utf-8'))
    finally:
        try:
            s.close()
        except Exception:
            pass


def find_app_pid(udid, bundle):
    rc, out, err, to = xcrun_sim(['spawn', udid, 'launchctl', 'list'], timeout=12)
    if to:
        return None, 'launchctl list 超时（模拟器 SpringBoard 可能被调试器断点阻塞）'
    pid = None
    for line in out.splitlines():
        parts = line.strip().split('\t')
        if len(parts) >= 3 and bundle in parts[-1]:
            p = parts[0].strip()
            if p.isdigit():
                pid = int(p)
                break
    if not pid:
        rc2, out2, _, _ = run_cmd(['/bin/ps', '-axo', 'pid,comm'], timeout=5)
        short = bundle.split('.')[-1]
        for line in out2.splitlines():
            s = line.strip()
            if ('.app/' + short) in s or s.endswith('/' + short) or (' ' + short) == s[-(len(short) + 1):]:
                m = re.match(r'^(\d+)\s+', s)
                if m:
                    pid = int(m.group(1))
                    break
    if not pid:
        return None, None
    rc3, st_out, _, _ = run_cmd(['/bin/ps', '-o', 'stat=', '-p', str(pid)], timeout=5)
    stat = st_out.strip()
    paused = False
    state_desc = 'running'
    if 'T' in stat:
        paused = True
        state_desc = 'paused'
    elif stat.startswith('X'):
        paused = True
        state_desc = 'dead'
    traced = ('X' in stat)
    return {'pid': pid, 'stat': stat, 'state': state_desc, 'paused': paused, 'traced': traced}, None


def status_cmd(args):
    proc, perr = find_app_pid(args.udid, args.bundle) if args.bundle else (None, None)
    res = {'ok': True, 'udid': args.udid, 'bundle': args.bundle or None, 'proc': proc, 'procError': perr}
    if args.bundle and proc:
        info = read_info(args.bundle)
        res['info'] = info
        res['helperAlive'] = bool(info and int(info.get('pid', -1)) == int(proc['pid']))
        if info:
            try:
                st = helper_rpc(info['port'], {'cmd': 'status'}, timeout=5.0)
                res['helper'] = st
                res['injected'] = bool(st.get('ok'))
            except Exception as e:
                res['injected'] = False
                res['helperError'] = str(e)
        else:
            res['injected'] = False
    else:
        res['injected'] = False
    print(json.dumps(res, ensure_ascii=False))
    return 0


def launch_cmd(args):
    os.makedirs(CAP_DIR, exist_ok=True)
    udid = args.udid
    bundle = args.bundle
    existing, perr = find_app_pid(udid, bundle)
    if perr and 'SpringBoard' in perr:
        print(json.dumps({
            'ok': False, 'code': 'simulator_busy',
            'error': perr,
            'hint': '模拟器有调试会话停在断点上，导致启动队列阻塞。请先在 Xcode 点 Continue 或停止调试后再试。'
        }, ensure_ascii=False))
        return 2

    if not args.no_terminate and existing:
        xcrun_sim(['terminate', udid, bundle], timeout=8)
        time.sleep(0.6)

    ip = info_path(bundle)
    try:
        if os.path.exists(ip):
            os.remove(ip)
    except Exception:
        pass

    env = dict(os.environ)
    env['SIMCTL_CHILD_MTL_CAPTURE_ENABLED'] = '1'
    env['SIMCTL_CHILD_METAL_CAPTURE_ENABLED'] = '1'
    env['SIMCTL_CHILD_MTL_DEBUG_LAYER'] = '0'
    env['SIMCTL_CHILD_METAL_DEBUG_ERROR_MODE'] = '0'
    env['SIMCTL_CHILD_DYLD_INSERT_LIBRARIES'] = DYLIB_PATH
    env['SIMCTL_CHILD_XC_CAP_BUNDLE'] = bundle

    rc, out, err, timed_out = run_cmd(
        ['/usr/bin/xcrun', 'simctl', 'launch', udid, bundle],
        timeout=20, env=env
    )
    if timed_out:
        proc, _ = find_app_pid(udid, bundle)
        hint = 'simctl launch 超过 20 秒未返回：该模拟器的 SpringBoard 启动队列可能被正在断点暂停的调试会话阻塞。'
        if proc:
            hint += ' 当前进程已拉起(pid=%s)，等待 helper 检查…' % proc['pid']
        log(hint)
        if not proc:
            print(json.dumps({'ok': False, 'code': 'launch_timeout', 'error': hint}, ensure_ascii=False))
            return 2
    elif rc != 0:
        print(json.dumps({
            'ok': False, 'code': 'launch_failed',
            'error': (err or out or 'simctl launch failed').strip()[:800]
        }, ensure_ascii=False))
        return 2

    deadline = time.time() + 10.0
    last_err = 'helper info 未生成'
    while time.time() < deadline:
        info = read_info(bundle)
        if info:
            try:
                st = helper_rpc(info['port'], {'cmd': 'status'}, timeout=3.0)
                proc, _ = find_app_pid(udid, bundle)
                if st.get('ok') and (not proc or int(info['pid']) == int(proc['pid'])):
                    print(json.dumps({
                        'ok': True, 'bundle': bundle, 'udid': udid,
                        'pid': int(info['pid']), 'helper': st,
                        'supports': bool(st.get('supports'))
                    }, ensure_ascii=False))
                    return 0
                last_err = 'helper pid 与应用 pid 不一致'
            except Exception as e:
                last_err = str(e)
        time.sleep(0.3)

    print(json.dumps({
        'ok': False, 'code': 'helper_not_ready',
        'error': 'App 已启动但抓帧 helper 未就绪：%s。请确认 App 链接了 Metal 且未被系统限制 DYLD 注入。' % last_err
    }, ensure_ascii=False))
    return 3


def allowed_trace_path(p):
    ap = os.path.realpath(p)
    allowed_roots = [os.path.realpath(CAP_DIR), os.path.realpath('/tmp')]
    return any(ap == r or ap.startswith(r + os.sep) for r in allowed_roots)


def load_history():
    try:
        with open(HISTORY_PATH, 'r', encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:
        return []


def save_history(items):
    os.makedirs(CAP_DIR, exist_ok=True)
    tmp = HISTORY_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(items[:50], f, ensure_ascii=False, indent=2)
    os.replace(tmp, HISTORY_PATH)


def append_history(entry):
    hist = load_history()
    hist = [h for h in hist if h.get('path') != entry.get('path')]
    hist.insert(0, entry)
    save_history(hist)


def trace_entry(path):
    meta = {}
    try:
        with open(path + '.xcmeta.json', 'r', encoding='utf-8') as f:
            meta = json.load(f)
    except Exception:
        pass
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except Exception:
                pass
    st = os.stat(path)
    name = os.path.basename(path.rstrip('/'))
    gp = path + '.xcgraph.json'
    return {
        'name': name,
        'path': path,
        'graphPath': gp if os.path.exists(gp) else '',
        'bytes': total,
        'mtime': st.st_mtime,
        'bundle': meta.get('bundle') or '',
        'udid': meta.get('udid') or '',
        'scope': meta.get('scope') or 'frame',
        'count': meta.get('count') or 1,
        'seconds': meta.get('seconds') or 0,
        'createdAt': meta.get('createdAt') or datetime.datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
    }


def capture_cmd(args):
    udid = args.udid
    bundle = args.bundle
    proc, perr = find_app_pid(udid, bundle)
    if perr:
        print(json.dumps({'ok': False, 'code': 'proc_check', 'error': perr}, ensure_ascii=False))
        return 2
    if not proc:
        print(json.dumps({
            'ok': False, 'code': 'not_running',
            'error': '目标 App 未在运行。请先点击「以抓帧模式启动 App」。'
        }, ensure_ascii=False))
        return 2
    if proc.get('paused'):
        print(json.dumps({
            'ok': False, 'code': 'paused',
            'error': '目标 App 当前处于暂停/调试状态（stat=%s），画面不会产生新的 present。请先在 Xcode 点击 Continue 继续运行，或用「以抓帧模式启动 App」重启为独立抓帧进程。' % proc.get('stat')
        }, ensure_ascii=False))
        return 2

    info = read_info(bundle)
    if not info or int(info['pid']) != int(proc['pid']):
        print(json.dumps({
            'ok': False, 'code': 'not_injected',
            'error': '当前运行的 App 未加载抓帧 helper（pid 不匹配或未注入）。请点击「以抓帧模式启动 App」注入后再抓帧。'
        }, ensure_ascii=False))
        return 2

    try:
        st = helper_rpc(info['port'], {'cmd': 'status'}, timeout=5.0)
    except Exception as e:
        print(json.dumps({'ok': False, 'code': 'helper_unreachable', 'error': '无法连接 helper：%s' % e}, ensure_ascii=False))
        return 2
    if not st.get('ok'):
        print(json.dumps({'ok': False, 'code': 'helper_bad', 'error': 'helper status 异常'}, ensure_ascii=False))
        return 2
    if st.get('mainResponsive') is False:
        print(json.dumps({
            'ok': False, 'code': 'paused_or_background',
            'error': '目标 App 主线程当前无响应（可能停在调试器断点、在后台挂起或卡死）。请先在 Xcode 点击 Continue 并切回前台后再抓帧。'
        }, ensure_ascii=False))
        return 2
    if st.get('capturing'):
        print(json.dumps({'ok': False, 'code': 'busy', 'error': '正在抓帧中，请稍候'}, ensure_ascii=False))
        return 2

    ts = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    safe_b = re.sub(r'[^A-Za-z0-9._-]', '_', bundle)
    out = args.out or os.path.join(CAP_DIR, '%s_%s.gputrace' % (safe_b, ts))
    if not os.path.isabs(out):
        out = os.path.join(CAP_DIR, out)
    if not out.endswith('.gputrace'):
        out += '.gputrace'
    os.makedirs(os.path.dirname(out), exist_ok=True)

    req = {
        'cmd': 'capture',
        'scope': args.scope,
        'count': int(args.count),
        'seconds': float(args.seconds),
        'path': out,
    }
    timeout_s = (float(args.seconds) + 45.0) if args.scope == 'time' else 90.0
    try:
        res = helper_rpc(info['port'], req, timeout=timeout_s)
    except Exception as e:
        print(json.dumps({'ok': False, 'code': 'rpc_error', 'error': '抓帧通信失败：%s' % e}, ensure_ascii=False))
        return 3

    if res.get('ok') and os.path.exists(out):
        entry = trace_entry(out)
        entry.update({'bundle': bundle, 'udid': udid, 'scope': args.scope, 'count': int(args.count), 'seconds': float(args.seconds)})
        if res.get('graphPath') and os.path.exists(res.get('graphPath')):
            entry['graphPath'] = res.get('graphPath')
        elif os.path.exists(out + '.xcgraph.json'):
            entry['graphPath'] = out + '.xcgraph.json'
        entry['createdAt'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        with open(out + '.xcmeta.json', 'w', encoding='utf-8') as f:
            json.dump(entry, f, ensure_ascii=False, indent=2)
        append_history(entry)
        entry['ok'] = True
        entry['doneFrames'] = res.get('doneFrames')
        entry['items'] = res.get('items')
        print(json.dumps(entry, ensure_ascii=False))
        return 0

    res['ok'] = False
    print(json.dumps(res, ensure_ascii=False))
    return 4


def list_cmd(args):
    os.makedirs(CAP_DIR, exist_ok=True)
    items = []
    for fn in os.listdir(CAP_DIR):
        if fn.endswith('.gputrace'):
            p = os.path.join(CAP_DIR, fn)
            try:
                items.append(trace_entry(p))
            except Exception:
                pass
    items.sort(key=lambda x: x.get('mtime', 0), reverse=True)
    print(json.dumps({'ok': True, 'items': items[:50]}, ensure_ascii=False))
    return 0


def open_cmd(args):
    p = args.path
    if not p.endswith('.gputrace') or not allowed_trace_path(p) or not os.path.exists(p):
        print(json.dumps({'ok': False, 'error': '非法或不存在的 .gputrace 路径'}, ensure_ascii=False))
        return 2
    rc, out, err, to = run_cmd(['/usr/bin/open', '-a', 'Xcode', p], timeout=15)
    print(json.dumps({'ok': rc == 0, 'path': p, 'error': '' if rc == 0 else (err or out)}, ensure_ascii=False))
    return 0 if rc == 0 else 2


def reveal_cmd(args):
    p = args.path
    if not p.endswith('.gputrace') or not allowed_trace_path(p) or not os.path.exists(p):
        print(json.dumps({'ok': False, 'error': '非法或不存在的 .gputrace 路径'}, ensure_ascii=False))
        return 2
    rc, out, err, to = run_cmd(['/usr/bin/open', '-R', p], timeout=15)
    print(json.dumps({'ok': rc == 0, 'path': p, 'error': '' if rc == 0 else (err or out)}, ensure_ascii=False))
    return 0 if rc == 0 else 2


def archive_cmd(args):
    p = args.path
    if not p.endswith('.gputrace') or not allowed_trace_path(p) or not os.path.exists(p):
        print(json.dumps({'ok': False, 'error': '非法或不存在的 .gputrace 路径'}, ensure_ascii=False))
        return 2
    os.makedirs(ZIP_DIR, exist_ok=True)
    base = os.path.basename(p.rstrip('/'))[:-len('.gputrace')]
    zp = os.path.join(ZIP_DIR, '%s_%d.zip' % (base, int(time.time())))
    rc, out, err, to = run_cmd(['/usr/bin/ditto', '-c', '-k', '--keepParent', p, zp], timeout=90)
    if rc != 0 or not os.path.exists(zp):
        print(json.dumps({'ok': False, 'error': 'ditto 打包失败：%s' % (err or out)}, ensure_ascii=False))
        return 3
    print(json.dumps({'ok': True, 'zipPath': zp, 'name': os.path.basename(zp)}, ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_st = sub.add_parser('status')
    p_st.add_argument('--udid', required=True)
    p_st.add_argument('--bundle', default='')

    p_la = sub.add_parser('launch')
    p_la.add_argument('--udid', required=True)
    p_la.add_argument('--bundle', required=True)
    p_la.add_argument('--no-terminate', action='store_true')

    p_ca = sub.add_parser('capture')
    p_ca.add_argument('--udid', required=True)
    p_ca.add_argument('--bundle', required=True)
    p_ca.add_argument('--scope', choices=['frame', 'time'], default='frame')
    p_ca.add_argument('--count', type=int, default=1)
    p_ca.add_argument('--seconds', type=float, default=1.0)
    p_ca.add_argument('--out', default='')

    sub.add_parser('list')

    for nm in ('open', 'reveal', 'archive'):
        sp = sub.add_parser(nm)
        sp.add_argument('--path', required=True)

    args = ap.parse_args()
    handlers = {
        'status': status_cmd,
        'launch': launch_cmd,
        'capture': capture_cmd,
        'list': list_cmd,
        'open': open_cmd,
        'reveal': reveal_cmd,
        'archive': archive_cmd,
    }
    return handlers[args.cmd](args)


if __name__ == '__main__':
    sys.exit(main())
