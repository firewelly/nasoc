#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sessiond —— nasoc 的后端服务（纯标准库）。

职责：
  1. 提供 tab 管理界面与静态资源（/srv/www）
  2. 会话管理 API（tmux 会话 = 一个项目 tab）
  3. WebSocket → tmux 桥：每个 WS 连接 fork 一个 PTY 跑 `tmux new -A -s <name>`，
     浏览器断开只杀 tmux client，会话本身保留（关窗续连）；exit 结束会话；
     容器/设备重启后全部消失。

约定：
  - 会话名：[A-Za-z0-9._-]{1,40}
  - 工作目录：必须位于 /volume* 或 /home 下（compose 已按原路径挂载）
  - 可选访问口令：/data/.term_pin（0600，entrypoint 已将安装参数迁出环境变量；
    回退 TERM_PIN 环境变量供本地开发）。启用时鉴权走 challenge-response 登录 +
    HttpOnly Cookie 会话（WS 握手自动携带），或 X-OC-PIN 请求头（命令行工具）。
    口令不再经 URL 查询参数传输（安全测试 2026-11-02 高危项修复）。
"""

import base64
import errno
import fcntl
import hashlib
import json
import os
import pty
import re
import secrets
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import termios
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WWW_DIR = "/srv/www"
PORT = 8080
PIN_FILE = "/data/.term_pin"
CONSENT_FILE = "/data/.privacy_consent"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

ALLOWED_ROOTS = []


def consent_granted():
    """首次使用隐私政策同意：服务端留痕（/data/.privacy_consent）。
    不依赖浏览器 localStorage——测试环境换浏览器/清缓存后弹窗依然强制出现。"""
    return os.path.isfile(CONSENT_FILE)


def _load_pin():
    """访问口令：优先读 0600 私有文件（凭据不驻留进程环境变量），
    回退 TERM_PIN 环境变量（本地开发调试用）。"""
    try:
        with open(PIN_FILE, "r", encoding="utf-8") as f:
            pin = f.read().strip()
        if pin:
            return pin
    except OSError:
        pass
    return os.environ.get("TERM_PIN", "").strip()


TERM_PIN = _load_pin()
# 口令只以 SHA-256 摘要参与比对；明文不进 URL、不进日志、不以变量驻留服务进程
PIN_HASH = hashlib.sha256(TERM_PIN.encode("utf-8")).hexdigest() if TERM_PIN else ""


def _resolve_roots():
    roots = []
    for name in os.listdir("/"):
        # UGOS Pro 卷为 /volume1…，飞牛 fnOS 卷为 /vol1…（2026-11-13 fnOS 实测）
        if re.match(r"^(volume|vol)\d+$", name):
            roots.append("/" + name)
    if os.path.isdir("/home"):
        roots.append("/home")
    # 开发调试可覆盖：OC_ROOTS="/tmp:/path"（生产不受影响）
    override = [p for p in os.environ.get("OC_ROOTS", "").split(":") if p]
    return override or roots


ALLOWED_ROOTS = _resolve_roots()
PATH_RE = re.compile(
    r"^/(" + "|".join(sorted((r.strip("/") for r in ALLOWED_ROOTS),
                             reverse=True)) + r")(/|$)") if ALLOWED_ROOTS else re.compile(r"$^")


class ClientError(Exception):
    pass


def opencode_version():
    """当前 opencode 版本（供 /api/info 与升级前后对比）"""
    try:
        p = subprocess.run(["/usr/local/bin/opencode", "--version"],
                           capture_output=True, timeout=20)
        return p.stdout.decode("utf-8", "replace").strip().splitlines()[0] \
            if p.returncode == 0 and p.stdout.strip() else "unknown"
    except Exception:
        return "unknown"


# ----------------------------------------------------------------------------
# tmux 封装
# ----------------------------------------------------------------------------

def tmux(*args, timeout=10):
    """执行 tmux 命令，返回 (rc, stdout)"""
    try:
        p = subprocess.run(["tmux", *args], capture_output=True, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 1, ""


def list_sessions():
    rc, out = tmux("list-sessions", "-F",
                   "#{session_name}\t#{session_path}\t#{session_created}\t"
                   "#{session_attached}\t#{session_windows}")
    sessions = []
    if rc == 0:
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 5:
                name, path, created, attached, windows = parts[:5]
                sessions.append({
                    "name": name,
                    "path": path,
                    "created": int(created) if created.isdigit() else 0,
                    "attached": attached not in ("0", ""),
                    "windows": int(windows) if windows.isdigit() else 1,
                })
    return sessions


def session_exists(name):
    return any(s["name"] == name for s in list_sessions())


def create_session(name, path):
    rc, out = tmux("new-session", "-d", "-s", name, "-c", path)
    if rc != 0:
        raise ClientError("tmux new-session 失败: %s" % out.strip())


def kill_session(name):
    tmux("kill-session", "-t", name)


def capture_pane(name, lines=300):
    """回放最近输出（带颜色转义），会话不存在时返回空"""
    if not session_exists(name):
        return ""
    rc, out = tmux("capture-pane", "-p", "-e", "-S", "-%d" % lines, "-t", name,
                   timeout=5)
    return out if rc == 0 else ""


def validate_name(name):
    if not NAME_RE.match(name):
        raise ClientError("会话名只能包含字母/数字/./_/-，且以字母或数字开头")
    # 避免与 tmux 目标语法冲突
    if name.startswith("."):
        raise ClientError("会话名不能以 . 开头")


def validate_path(path):
    path = os.path.realpath(path)
    if not PATH_RE.match(path):
        raise ClientError("目录必须在 %s 下" % "、".join(ALLOWED_ROOTS))
    if not os.path.isdir(path):
        raise ClientError("目录不存在: %s" % path)
    return path


def list_dirs(path):
    path = validate_path(path)
    dirs = []
    try:
        for entry in sorted(os.scandir(path), key=lambda e: e.name.lower()):
            try:
                if entry.is_dir(follow_symlinks=True) and not entry.name.startswith("."):
                    dirs.append(entry.name)
            except OSError:
                continue
    except OSError:
        pass
    return {"path": path, "dirs": dirs[:500]}


# ----------------------------------------------------------------------------
# WebSocket（RFC6455 服务端，够用实现）
# ----------------------------------------------------------------------------

class WebSocket:
    def __init__(self, sock):
        self.sock = sock
        self._send_lock = threading.Lock()
        self.closed = False

    @staticmethod
    def handshake(handler):
        key = handler.headers.get("Sec-WebSocket-Key", "")
        if not key:
            raise ClientError("缺少 Sec-WebSocket-Key")
        accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        handler.send_response_only(101, "Switching Protocols")
        handler.send_header("Upgrade", "websocket")
        handler.send_header("Connection", "Upgrade")
        handler.send_header("Sec-WebSocket-Accept", accept)
        handler.end_headers()
        handler.wfile.flush()

    def recv_frame(self):
        """返回 (opcode, payload)；连接关闭返回 (None, b'')"""
        hdr = self._read_exact(2)
        if hdr is None:
            return None, b""
        fin = hdr[0] & 0x80
        opcode = hdr[0] & 0x0F
        masked = hdr[1] & 0x80
        length = hdr[1] & 0x7F
        if length == 126:
            ext = self._read_exact(2)
            if ext is None:
                return None, b""
            length = struct.unpack(">H", ext)[0]
        elif length == 127:
            ext = self._read_exact(8)
            if ext is None:
                return None, b""
            length = struct.unpack(">Q", ext)[0]
        mask = self._read_exact(4) if masked else b"\x00\x00\x00\x00"
        if mask is None:
            return None, b""
        payload = self._read_exact(length) if length else b""
        if payload is None:
            return None, b""
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        if not fin:
            # 分片：循环收后续帧
            while True:
                op2, p2 = self.recv_frame()
                if op2 is None:
                    return None, b""
                if op2 == 0:  # continuation
                    payload += p2
                    if len(payload) > 1 << 20:
                        return None, b""
                    continue
                if op2 in (8, 9):  # 控制帧可出现在分片间
                    return op2, p2
                return op2, p2  # 不规范流，直接返回
        return opcode, payload

    def _read_exact(self, n):
        data = b""
        while len(data) < n:
            try:
                chunk = self.sock.recv(n - len(data))
            except OSError:
                return None
            if not chunk:
                return None
            data += chunk
        return data

    def send_frame(self, opcode, payload):
        if self.closed:
            return False
        header = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header += bytes([n])
        elif n < 1 << 16:
            header += bytes([126]) + struct.pack(">H", n)
        else:
            header += bytes([127]) + struct.pack(">Q", n)
        try:
            with self._send_lock:
                self.sock.sendall(header + payload)
            return True
        except OSError:
            self.closed = True
            return False

    def send_text(self, text):
        return self.send_frame(0x1, text.encode("utf-8"))

    def send_binary(self, data):
        return self.send_frame(0x2, data)

    def send_ping(self, data=b""):
        return self.send_frame(0x9, data)

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.send_frame(0x8, b"")
            except Exception:
                pass
            try:
                self.sock.close()
            except Exception:
                pass


# ----------------------------------------------------------------------------
# PTY 会话桥
# ----------------------------------------------------------------------------

class PtyBridge(threading.Thread):
    """一个 WS 连接 ↔ 一个 tmux client PTY"""

    def __init__(self, ws, name, path):
        super().__init__(daemon=True)
        self.ws = ws
        self.name = name
        self.path = path
        self.master_fd = None
        self.pid = None

    def spawn(self, cols, rows):
        pid, fd = pty.fork()
        if pid == 0:  # 子进程：tmux attach-or-create
            try:
                os.environ["TERM"] = "xterm-256color"
                os.environ["COLORTERM"] = "truecolor"
                os.chdir(self.path)
                os.execvp("tmux", ["tmux", "new-session", "-A", "-s",
                                   self.name, "-c", self.path])
            except Exception:
                os._exit(127)
        self.pid, self.master_fd = pid, fd
        self.set_size(cols, rows)

    def set_size(self, cols, rows):
        if self.master_fd is None:
            return
        try:
            winsize = struct.pack("HHHH", max(rows, 2), max(cols, 2), 0, 0)
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, winsize)
        except OSError:
            pass

    def run(self):
        stop = threading.Event()

        def pump_output():
            while not stop.is_set():
                try:
                    r, _, _ = select.select([self.master_fd], [], [], 0.5)
                except OSError:
                    break
                if self.master_fd not in r:
                    continue
                try:
                    data = os.read(self.master_fd, 65536)
                except OSError:
                    break
                if not data:
                    break
                if not self.ws.send_binary(data):
                    break
            stop.set()
            try:
                self.ws.close()
            except Exception:
                pass

        out_thread = threading.Thread(target=pump_output, daemon=True)
        out_thread.start()

        try:
            while not stop.is_set():
                opcode, payload = self.ws.recv_frame()
                if opcode is None:
                    break
                if opcode == 0x8:  # close
                    break
                if opcode == 0x9:  # ping
                    self.ws.send_frame(0xA, payload)
                    continue
                if opcode not in (0x1, 0x2):
                    continue
                if opcode == 0x1:
                    # 文本帧 = 控制消息（resize / ping）；普通键盘输入走二进制帧
                    text = payload.decode("utf-8", "replace")
                    if text.startswith('{"resize"'):
                        try:
                            msg = json.loads(text)
                            self.set_size(msg["resize"][0], msg["resize"][1])
                            continue
                        except (ValueError, KeyError, TypeError):
                            pass
                    if text.startswith('{"ping"'):
                        continue
                    continue
                try:
                    os.write(self.master_fd, payload)
                except OSError:
                    break
        except Exception:
            pass
        finally:
            stop.set()
            try:
                self.ws.close()
            except Exception:
                pass
            # 关闭 PTY：只结束 tmux client，会话保留
            if self.master_fd is not None:
                try:
                    os.close(self.master_fd)
                except OSError:
                    pass
            if self.pid:
                try:
                    os.kill(self.pid, signal.SIGHUP)
                except OSError:
                    pass
                try:
                    os.waitpid(self.pid, os.WNOHANG)
                except OSError:
                    pass
            out_thread.join(timeout=2)


# ----------------------------------------------------------------------------
# 访问口令鉴权：challenge-response 登录 + HttpOnly Cookie 会话
#   - 登录：GET /api/pin-challenge 取一次性 nonce（60s 有效），
#           POST /api/pin-login 提交 sha256(nonce + sha256(PIN))——明文口令不出浏览器
#   - 会话：登录成功下发随机 token 到 HttpOnly Cookie（30 天），浏览器后续
#           请求（含 WebSocket 握手）自动携带；token 仅存服务端内存，重启即失效
#   - 兼容：X-OC-PIN 请求头携带明文口令（命令行/测试工具）
#   - 已移除 URL ?pin= 查询参数支持（2026-11-02 安全测试高危项）
# ----------------------------------------------------------------------------

AUTH_COOKIE = "oc_pin"
TOKEN_TTL = 30 * 24 * 3600
CHALLENGE_TTL = 60
_auth_lock = threading.Lock()
_tokens = {}       # 会话 token -> 过期时间戳（内存，重启即失效）
_challenges = {}   # 一次性 nonce -> 过期时间戳


def _prune_locked(now):
    for d in (_tokens, _challenges):
        for k in [k for k, exp in d.items() if exp < now]:
            d.pop(k, None)


def hash_pin(raw):
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


def issue_challenge():
    now = time.time()
    nonce = secrets.token_hex(16)
    with _auth_lock:
        _prune_locked(now)
        _challenges[nonce] = now + CHALLENGE_TTL
    return nonce


def login(resp_hash, nonce):
    """校验 challenge-response；成功返回会话 token，失败返回 None（轻微限速）"""
    if not TERM_PIN:
        return None
    with _auth_lock:
        exp = _challenges.pop(nonce if isinstance(nonce, str) else "", 0)
    if not exp or exp < time.time():
        time.sleep(0.6)  # 失败限速，抑制爆破
        return None
    expect = hashlib.sha256((nonce + PIN_HASH).encode("utf-8")).hexdigest()
    if not secrets.compare_digest(resp_hash.lower(), expect):
        time.sleep(0.6)
        return None
    token = secrets.token_hex(32)
    with _auth_lock:
        _prune_locked(time.time())
        _tokens[token] = time.time() + TOKEN_TTL
    return token


def token_valid(token):
    if not token:
        return False
    with _auth_lock:
        exp = _tokens.get(token, 0)
        if exp and exp >= time.time():
            return True
        _tokens.pop(token, None)
    return False




# ----------------------------------------------------------------------------
# HTTP 服务
# ----------------------------------------------------------------------------

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "nasoc/0.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    # -- 工具 --

    def check_pin(self, query=None):
        """鉴权：HttpOnly Cookie 会话（浏览器，含 WS 握手自动携带）
        或 X-OC-PIN 请求头（命令行工具）。不接受 URL 查询参数中的口令。"""
        if not TERM_PIN:
            return True
        header_pin = self.headers.get("X-OC-PIN", "")
        if header_pin:
            return secrets.compare_digest(hash_pin(header_pin), PIN_HASH)
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == AUTH_COOKIE:
                return token_valid(v)
        return False

    def send_redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def send_html(self, html, code=200):
        body = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def consent_page(self, declined=False):
        """首次使用隐私政策同意页（服务端强制：未同意前所有路径 302 到此页）。
        同意写入 /data/.privacy_consent（服务端留痕，不依赖浏览器存储）。"""
        decline_html = ('<div class="err">未同意隐私政策时无法使用本应用。</div>'
                        if declined else "")
        html = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NasOC 编程终端 · 隐私政策与用户协议</title>
<style>
body{font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;
     background:#101014;color:#e6e6ea;margin:0;padding:24px;
     display:flex;justify-content:center}
.card{background:#18181d;border-radius:12px;max-width:760px;width:100%;
      padding:28px;box-sizing:border-box}
h1{font-size:20px;margin:0 0 14px;color:#e6e6ea}
h3{font-size:15px;margin:16px 0 8px;color:#7aa2e3}
p,li{line-height:1.7;font-size:14px;color:#c9c9d1}
ul{margin:8px 0;padding-left:20px}
a{color:#7aa2e3}
.btn{display:inline-block;background:#2f7d5f;color:#fff;border:0;border-radius:8px;
     padding:10px 26px;font-size:15px;cursor:pointer;margin-top:18px}
.btn.secondary{background:#33333a;color:#c9c9d1}
.err{color:#e05555;font-size:14px;margin-top:14px}
.privacy-body{max-height:46vh;overflow:auto;border:1px solid #2a2a33;
              border-radius:8px;padding:16px}
.meta{color:#8a8a96;font-size:12px;margin-top:14px}
</style></head><body><div class="card">
<h1>隐私政策与用户协议</h1>
<p><b>NasOC 编程终端</b> 是一款运行在您自有 NAS 设备上的本地编程工具。在使用前，请阅读并同意以下条款：</p>
<div class="privacy-body">
<h3>一、数据安全</h3>
<ul>
<li>本应用<b>没有开发者侧服务器</b>，所有数据存储在您的 NAS 设备本地</li>
<li>我们不上传、不收集、不分析任何用户个人信息或使用行为</li>
<li>您的代码、配置、凭据完全由您自己掌控</li>
</ul>
<h3>二、第三方服务</h3>
<ul>
<li>AI 编程功能需由您自行配置第三方模型服务商的 API Key</li>
<li>与模型服务商的交互由您主动发起，相关数据政策以服务商条款为准</li>
<li>我们推荐使用已完成国家算法备案的正规服务商</li>
</ul>
<h3>三、用户责任</h3>
<ul>
<li>请妥善保管您的 API Key 和访问口令</li>
<li>请遵守所在国家/地区的法律法规</li>
<li>请勿将本工具用于非法用途</li>
</ul>
<p style="margin-top:16px;">完整的隐私政策请查看：<a href="https://github.com/firewelly/nasoc/blob/main/PRIVACY.md" target="_blank">隐私政策全文</a></p>
</div>
""" + decline_html + """
<button class="btn" onclick="agree()">同意并使用</button>
<button class="btn secondary" onclick="decline()">不同意</button>
<div id="declineBox" class="err" style="display:none">未同意隐私政策时无法使用本应用。您可随时刷新本页重新选择。</div>
<p class="meta">同意记录将保存在本 NAS 设备上（不含任何个人信息）。</p>
<script>
async function agree(){
  try { await fetch('/api/consent', {method:'POST'}); } catch(e) {}
  try { localStorage.setItem('nasoc_privacy_consent', Date.now().toString()); } catch(e) {}
  location.href = '/';
}
function decline(){
  document.getElementById('declineBox').style.display = 'block';
}
</script>
</div></body></html>"""
        return html

    def send_json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, rel):
        path = os.path.realpath(os.path.join(WWW_DIR, rel))
        if not path.startswith(os.path.realpath(WWW_DIR) + os.sep) and \
                path != os.path.realpath(WWW_DIR):
            self.send_json({"error": "forbidden"}, 403)
            return
        if not os.path.isfile(path):
            self.send_json({"error": "not found"}, 404)
            return
        ctype = CONTENT_TYPES.get(os.path.splitext(path)[1], "application/octet-stream")
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

    def read_body_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 1 << 20:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ClientError("请求体不是合法 JSON")

    # -- 路由 --

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/api/health":
                self.send_json({"ok": True, "ts": int(time.time())})
            elif path == "/consent":
                declined = query.get("declined") == ["1"]
                return self.send_html(self.consent_page(declined))
            elif path == "/privacy":
                return self.send_html(self.consent_page(False))
            elif not consent_granted():
                # 首次使用强制同意：未同意前所有路径 302 到同意页
                # （服务端强制，不依赖浏览器 localStorage；/api/health 除外保证平台探活）
                return self.send_redirect("/consent")
            elif path == "/api/pin-challenge":
                if not TERM_PIN:
                    self.send_json({"error": "未启用访问口令"}, 404)
                    return
                self.send_json({"nonce": issue_challenge()})
            elif path == "/api/info":
                valid = self.check_pin() if TERM_PIN else None
                self.send_json({
                    "pinRequired": bool(TERM_PIN),
                    "valid": valid,
                    "opencodeVersion": opencode_version(),
                    "dataDir": "/data",
                })
            elif path == "/api/sessions":
                if not self.check_pin():
                    self.send_json({"error": "需要访问口令"}, 401)
                    return
                self.send_json({"sessions": list_sessions()})
            elif path == "/api/browse":
                if not self.check_pin():
                    self.send_json({"error": "需要访问口令"}, 401)
                    return
                target = (query.get("path") or [""])[0] or _default_root()
                self.send_json(list_dirs(target))
            elif path.startswith("/ws/"):
                self.handle_ws(path[len("/ws/"):], query)
            elif path == "/" or path == "/index.html":
                self.send_file("index.html")
            elif path == "/term.html":
                self.send_file("term.html")
            elif path.startswith("/vendor/") or path.startswith("/app/"):
                self.send_file(path.lstrip("/"))
            else:
                self.send_json({"error": "not found"}, 404)
        except ClientError as e:
            try:
                self.send_json({"error": str(e)}, 400)
            except OSError:
                pass
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if parsed.path == "/api/consent":
                # 首次使用隐私政策同意：服务端留痕（0700 文件，不含个人信息）
                try:
                    fd = os.open(CONSENT_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    os.write(fd, str(int(time.time())).encode("utf-8"))
                    os.close(fd)
                except OSError:
                    pass
                return self.send_json({"ok": True})
            if parsed.path == "/api/pin-login":
                if not TERM_PIN:
                    self.send_json({"error": "未启用访问口令"}, 404)
                    return
                body = self.read_body_json()
                nonce = str(body.get("nonce", ""))
                resp = str(body.get("response", ""))
                token = login(resp, nonce)
                if not token:
                    self.send_json({"error": "口令不对，再试试"}, 401)
                    return
                cookie = ("%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d"
                          % (AUTH_COOKIE, token, TOKEN_TTL))
                self.send_json({"ok": True}, headers={"Set-Cookie": cookie})
            elif parsed.path == "/api/sessions":
                if not self.check_pin():
                    self.send_json({"error": "需要访问口令"}, 401)
                    return
                body = self.read_body_json()
                name = str(body.get("name", "")).strip()
                path = str(body.get("path", "")).strip()
                validate_name(name)
                path = validate_path(path)
                if session_exists(name):
                    raise ClientError("会话已存在: %s" % name)
                create_session(name, path)
                self.send_json({"ok": True, "name": name, "path": path})
            elif parsed.path == "/api/upgrade-opencode":
                if not self.check_pin():
                    self.send_json({"error": "需要访问口令"}, 401)
                    return
                before = opencode_version()
                try:
                    p = subprocess.run(["/usr/local/bin/nasoc-update"], capture_output=True,
                                       timeout=900)
                    out = (p.stdout.decode("utf-8", "replace")
                           + p.stderr.decode("utf-8", "replace")).strip()
                    rc = p.returncode
                except subprocess.TimeoutExpired:
                    out, rc = "升级超时（15 分钟）", 1
                after = opencode_version()
                self.send_json({"ok": rc == 0, "before": before, "after": after,
                                "output": out[-4000:]})
            else:
                self.send_json({"error": "not found"}, 404)
        except ClientError as e:
            self.send_json({"error": str(e)}, 400)

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/api/sessions/"):
            if not self.check_pin():
                self.send_json({"error": "需要访问口令"}, 401)
                return
            name = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1])
            validate_name(name)
            kill_session(name)
            self.send_json({"ok": True})
        else:
            self.send_json({"error": "not found"}, 404)

    # -- WebSocket --

    def handle_ws(self, encoded, query):
        if not self.check_pin():
            try:
                self.send_json({"error": "需要访问口令"}, 401)
            except OSError:
                pass
            return
        name = urllib.parse.unquote(encoded.split("/")[0])
        try:
            validate_name(name)
        except ClientError as e:
            self.send_json({"error": str(e)}, 400)
            return
        path = (query.get("path") or [""])[0]
        try:
            # 空 path：已有会话时 tmux 自带工作目录；新会话落到默认根
            path = validate_path(path) if path else _default_root()
        except ClientError:
            path = _default_root()

        if not hasattr(self, "connection"):
            return
        self.close_connection = True
        WebSocket.handshake(self)

        raw = self.connection  # 升级后原始 socket
        ws = WebSocket(raw)
        cols = int((query.get("cols") or ["120"])[0]) 
        rows = int((query.get("rows") or ["32"])[0])
        bridge = PtyBridge(ws, name, path)
        bridge.spawn(cols, rows)
        # 回放最近输出（新会话为空串）
        replay = capture_pane(name, lines=200)
        if replay:
            ws.send_binary(replay.encode("utf-8"))
        bridge.run()


def _default_root():
    for root in ALLOWED_ROOTS:
        if os.path.isdir(root):
            return root
    return "/"


def main():
    # 转发 SIGTERM → 优雅退出（tmux server 会随容器一起结束）
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print("[sessiond] listening on :%d (pin=%s)" % (PORT, "on" if TERM_PIN else "off"),
          flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
