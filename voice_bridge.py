# -*- coding: utf-8 -*-
"""
手机语音 -> 电脑光标 直贴工具
================================
手机浏览器打开本工具提供的页面，说话（或用手机输入法的语音键盘），
点一下发送，文字会直接出现在电脑当前光标处——不用复制、不用粘贴。

原理：HTTP 服务收到文字 -> 写入 Windows 剪贴板 -> 模拟 Ctrl+V。

用法：
    python voice_bridge.py                # 默认端口 8765，启动 3 秒后最小化窗口
    python voice_bridge.py --port 9000    # 换端口
    python voice_bridge.py --keep-window  # 不最小化窗口（调试用）

停止：手机页面上的「停止服务」按钮，或电脑端 Ctrl+C。
"""

import argparse
import ctypes
import json
import os
import secrets
import socket
import sys
import threading
import time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# ---------- Windows 剪贴板 & 按键 ----------

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
VK_CONTROL = 0x11
VK_RETURN = 0x0D
VK_BACK = 0x08
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_A = 0x41
VK_C = 0x43
VK_V = 0x56
KEYEVENTF_KEYUP = 0x0002

KEY_MAP = {
    "left": VK_LEFT, "up": VK_UP, "right": VK_RIGHT, "down": VK_DOWN,
    "back": VK_BACK, "enter": VK_RETURN,
}

kernel32 = ctypes.windll.kernel32
user32 = ctypes.windll.user32

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = wintypes.LPVOID
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.restype = wintypes.BOOL
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.CloseClipboard.argtypes = []
user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
kernel32.GetConsoleWindow.restype = wintypes.HWND
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]


def set_clipboard(text):
    """把文字写入 Windows 剪贴板。"""
    data = text.encode("utf-16-le") + b"\x00\x00"
    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not h_mem:
        raise ctypes.WinError()
    ptr = kernel32.GlobalLock(h_mem)
    if not ptr:
        kernel32.GlobalFree(h_mem)
        raise ctypes.WinError()
    ctypes.memmove(ptr, data, len(data))
    kernel32.GlobalUnlock(h_mem)

    if not user32.OpenClipboard(None):
        raise ctypes.WinError()
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            raise ctypes.WinError()
    finally:
        user32.CloseClipboard()


def tap_key(vk):
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)


def ctrl_key(vk):
    """按住 Ctrl + 某键。"""
    user32.keybd_event(VK_CONTROL, 0, 0, 0)
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
    user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)


def send_command(action):
    """执行编辑命令：方向键 / 删除 / 全选 / 复制 / 粘贴 / 回车。"""
    if action in KEY_MAP:
        tap_key(KEY_MAP[action])
    elif action == "selectall":
        ctrl_key(VK_A)
    elif action == "copy":
        ctrl_key(VK_C)
    elif action == "paste":
        ctrl_key(VK_V)
    elif action == "delete":
        tap_key(0x2E)  # VK_DELETE，向后删
    else:
        raise ValueError(f"未知命令: {action}")


def paste_text(text, press_enter=False):
    """写入剪贴板并模拟 Ctrl+V；可选粘贴后按回车。"""
    set_clipboard(text)
    time.sleep(0.08)
    user32.keybd_event(VK_CONTROL, 0, 0, 0)
    user32.keybd_event(VK_V, 0, 0, 0)
    user32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
    user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
    if press_enter:
        time.sleep(0.12)
        tap_key(VK_RETURN)


def minimize_console():
    try:
        hwnd = kernel32.GetConsoleWindow()
        if hwnd:
            user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
    except Exception:
        pass


def lan_ip():
    """挑一个最可能是局域网的 IP：优先 192.168.x / 10.x / 172.16-31.x。"""
    import ipaddress
    candidates = []
    try:
        host = socket.gethostname()
        for info in socket.getaddrinfo(host, None, socket.AF_INET):
            candidates.append(info[4][0])
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        candidates.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass

    def score(ip):
        if ip.startswith("192.168."):
            return 3
        if ip.startswith("10."):
            return 2
        if ip.startswith("172."):
            parts = ip.split(".")
            if 16 <= int(parts[1]) <= 31:
                return 2
        if ip.startswith("100.64."):  # CGNAT / Tailscale
            return 1
        return 0

    seen = set()
    ranked = []
    for ip in candidates:
        if ip in seen or ip.startswith("127.") or ip.startswith("169.254.") or ip.startswith("198.18."):
            continue
        seen.add(ip)
        try:
            if ipaddress.ip_address(ip).is_private:
                ranked.append((score(ip), ip))
        except Exception:
            pass
    if ranked:
        ranked.sort(reverse=True)
        return ranked[0][1]
    return candidates[0] if candidates else "127.0.0.1"


def make_qr(url, path):
    """生成二维码图片；qrcode 库不可用时跳过，不影响主功能。"""
    try:
        import qrcode
        img = qrcode.make(url)
        img.save(path)
        return True
    except Exception:
        return False


# ---------- 手机端页面 ----------

PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<title>语音直贴</title>
<style>
  :root { color-scheme: light dark; }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  body {
    margin: 0; padding: 20px 18px 225px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: #f5f6f8; color: #1c1e21;
    max-width: 560px; margin-inline: auto;
  }
  @media (prefers-color-scheme: dark) {
    body { background: #15171a; color: #e8eaed; }
    .card { background: #202327 !important; border-color: #303338 !important; }
    textarea { background: #15171a !important; color: #e8eaed !important; border-color: #303338 !important; }
    .log { background: #15171a !important; }
    .actionbar { background: #202327 !important; border-color: #303338 !important; }
  }
  h1 { font-size: 21px; font-weight: 600; margin: 0 0 4px; letter-spacing: .3px; }
  .sub { font-size: 13px; color: #6b7280; margin: 0 0 20px; line-height: 1.55; }
  .card { background: #fff; border: 1px solid #e5e7eb; border-radius: 14px; padding: 16px; margin-bottom: 14px; }
  textarea {
    width: 100%; min-height: 108px; resize: vertical;
    border: 1px solid #d1d5db; border-radius: 10px; padding: 12px;
    font-size: 17px; line-height: 1.5; background: #fff; color: #1c1e21;
    font-family: inherit; outline: none;
  }
  textarea:focus { border-color: #2563eb; box-shadow: 0 0 0 3px rgba(37,99,235,.12); }
  .row { display: flex; gap: 10px; margin-top: 12px; }
  button {
    border: 0; border-radius: 10px; padding: 14px 16px;
    font-size: 16px; font-weight: 600; font-family: inherit;
    cursor: pointer; transition: opacity .15s, transform .08s;
  }
  button:active { transform: scale(.98); }
  button:disabled { opacity: .45; cursor: default; }
  .primary { flex: 1; background: #2563eb; color: #fff; }
  .voice { flex: 1; background: #0f766e; color: #fff; }
  .ghost { background: #e5e7eb; color: #374151; }
  @media (prefers-color-scheme: dark) { .ghost { background: #303338; color: #e8eaed; } }
  .opts { display: flex; align-items: center; gap: 18px; margin-top: 14px; font-size: 14px; flex-wrap: wrap; }
  .opts label { display: flex; align-items: center; gap: 7px; cursor: pointer; }
  input[type=checkbox] { width: 17px; height: 17px; accent-color: #2563eb; }
  .status { font-size: 13px; color: #6b7280; min-height: 20px; margin-top: 10px; }
  .status.ok { color: #15803d; }
  .status.err { color: #dc2626; }
  .log { background: #f9fafb; border-radius: 8px; padding: 10px 12px; font-size: 12px; color: #6b7280; line-height: 1.7; max-height: 130px; overflow-y: auto; }
  .tip { font-size: 12px; color: #6b7280; line-height: 1.65; margin: 8px 0 0; }
  .hide { display: none; }
  .actionbar {
    position: fixed; left: 0; right: 0; bottom: 0; z-index: 10;
    max-width: 560px; margin-inline: auto;
    background: #fff; border-top: 1px solid #e5e7eb;
    padding: 12px 18px 14px;
    box-shadow: 0 -4px 18px rgba(0,0,0,.07);
  }
  .actionbar .row { margin-top: 0; gap: 12px; }
  .actionbar button {
    padding: 17px 12px; font-size: 17px; border-radius: 12px;
    touch-action: none; user-select: none; -webkit-user-select: none;
    -webkit-touch-callout: none;
  }
  .actionbar .status { margin: 0 0 10px; text-align: center; font-size: 13px; min-height: 19px; }
  .actionbar .voice { min-height: 58px; }
  .keys { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
  .keys button {
    flex: 1 1 auto; min-width: 54px; padding: 11px 4px;
    font-size: 14px; font-weight: 500; border-radius: 9px;
    background: #eff1f4; color: #374151;
  }
  @media (prefers-color-scheme: dark) { .keys button { background: #303338; color: #e8eaed; } }
  .keys button:active { background: #d9dde3; }
  @media (prefers-color-scheme: dark) { .keys button:active { background: #3d4147; } }
</style>
</head>
<body>
  <h1>语音直贴</h1>
  <p class="sub">① 电脑上点一下要输入的框 → ② 这里点输入框，按键盘上的麦克风说话 → ③ 说完停一下，文字自动贴到电脑。</p>

  <div class="card">
    <textarea id="txt" placeholder="点这里调出键盘，再点键盘上的麦克风说话…"></textarea>
    <div class="opts">
      <label><input type="checkbox" id="auto" checked> 说完自动发送</label>
      <label><input type="checkbox" id="enter"> 发送后按回车</label>
      <label><input type="checkbox" id="clear" checked> 发送后清空</label>
    </div>
  </div>

  <div class="card">
    <div style="font-size:13px;font-weight:600;margin-bottom:8px;">最近发送</div>
    <div class="log" id="log">（暂无）</div>
    <button class="ghost hide" id="stop" style="width:100%;margin-top:12px;">停止电脑端服务</button>
  </div>

  <p class="tip" id="tip"></p>

  <div class="actionbar">
    <div class="status" id="status"></div>
    <div class="row">
      <button class="voice" id="mic">调出键盘说话</button>
      <button class="primary" id="send">发送到电脑</button>
    </div>
    <div class="keys">
      <button data-key="left">←</button>
      <button data-key="up">↑</button>
      <button data-key="down">↓</button>
      <button data-key="right">→</button>
      <button data-key="back">删除</button>
      <button data-key="selectall">全选</button>
      <button data-key="copy">复制</button>
      <button data-key="paste">粘贴</button>
    </div>
  </div>

<script>
const TOKEN = new URLSearchParams(location.search).get('t') || '';
const $ = id => document.getElementById(id);
const txt = $('txt'), status = $('status'), log = $('log');
let logs = [];

/* 底栏始终贴在可视区底部（键盘弹起时贴键盘上沿），高度不变不跳动 */
const bar = document.querySelector('.actionbar');
function placeBar() {
  const vv = window.visualViewport;
  if (!vv) return;
  const gap = Math.max(0, window.innerHeight - vv.height - vv.offsetTop);
  bar.style.bottom = gap + 'px';
}
if (window.visualViewport) {
  window.visualViewport.addEventListener('resize', placeBar);
  window.visualViewport.addEventListener('scroll', placeBar);
  placeBar();
}

/* 点底栏按钮时不让输入框失焦，键盘就不会收起（不影响 click） */
document.querySelectorAll('.actionbar button').forEach(b => {
  b.addEventListener('mousedown', e => {
    if (document.activeElement === txt) e.preventDefault();
  });
});

function say(msg, type) {
  status.textContent = msg;
  status.className = 'status' + (type ? ' ' + type : '');
}

function addLog(text) {
  logs.unshift(text);
  logs = logs.slice(0, 8);
  log.textContent = logs.length ? logs.map(x => '· ' + x).join('\\n') : '（暂无）';
}

async function send(text) {
  text = (text || '').trim();
  if (!text) { say('先说点什么吧', 'err'); return; }
  say('发送中…');
  try {
    const r = await fetch('/api/paste', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Token': TOKEN },
      body: JSON.stringify({ text, enter: $('enter').checked })
    });
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.error || '发送失败');
    say('已贴到电脑 ✓', 'ok');
    addLog(text.length > 40 ? text.slice(0, 40) + '…' : text);
    if ($('clear').checked) txt.value = '';
  } catch (e) {
    say('失败：' + e.message, 'err');
  }
}

$('send').onclick = () => send(txt.value);

async function key(action) {
  say('发送按键…');
  try {
    const r = await fetch('/api/key', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Token': TOKEN },
      body: JSON.stringify({ action })
    });
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.error || '失败');
    say('已执行 ' + action + ' ✓', 'ok');
  } catch (e) { say('失败：' + e.message, 'err'); }
}
document.querySelectorAll('.keys button').forEach(b => {
  b.onclick = () => key(b.dataset.key);
});

/* ---- 用手机输入法语音：点输入框调出键盘，说完停顿自动发送 ---- */
let autoTimer = null;
let composing = false;

txt.addEventListener('compositionstart', () => { composing = true; });
txt.addEventListener('compositionend', () => { composing = false; scheduleAuto(); });

function scheduleAuto() {
  if (!$('auto').checked || composing) return;
  clearTimeout(autoTimer);
  autoTimer = setTimeout(() => {
    if (txt.value.trim()) send(txt.value);
  }, 1200);  // 停顿 1.2 秒视为说完
}

txt.addEventListener('input', () => {
  if (!composing) scheduleAuto();
});

// 键盘上的发送/回车键也能触发（Shift+Enter 保留换行）
txt.addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey && !composing) {
    e.preventDefault();
    clearTimeout(autoTimer);
    send(txt.value);
  }
});

$('mic').onclick = () => {
  txt.focus();
  say('点键盘上的麦克风说话，说完停一下自动发送');
};

$('stop').classList.remove('hide');
$('stop').onclick = async () => {
  if (!confirm('确定关闭电脑上的服务吗？')) return;
  await fetch('/api/stop', { method: 'POST', headers: { 'X-Token': TOKEN } });
  document.body.innerHTML = '<p style="font-size:16px;padding:40px;text-align:center;">服务已停止，可以关闭本页。</p>';
};
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    token = ""
    server_ref = None

    def log_message(self, fmt, *args):
        pass

    def _auth(self):
        # 局域网个人工具：不校验令牌，避免服务重启后旧页面失效。
        return True

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/") and not self.path.startswith("/api"):
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if not self._auth():
            self._json({"ok": False, "error": "令牌无效"}, 403)
            return
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            self._json({"ok": False, "error": "格式错误"}, 400)
            return

        if self.path == "/api/paste":
            text = str(data.get("text", ""))
            if not text.strip():
                self._json({"ok": False, "error": "内容为空"}, 400)
                return
            try:
                paste_text(text, bool(data.get("enter")))
                self._json({"ok": True})
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
        elif self.path == "/api/key":
            action = str(data.get("action", ""))
            try:
                send_command(action)
                self._json({"ok": True})
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
        elif self.path == "/api/stop":
            self._json({"ok": True})
            srv = self.__class__.server_ref
            threading.Timer(0.3, lambda: srv.shutdown()).start()
        else:
            self._json({"ok": False, "error": "未找到"}, 404)


def main():
    ap = argparse.ArgumentParser(description="手机语音直贴到电脑")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="", help="手动指定 IP（自动检测不对时用）")
    ap.add_argument("--keep-window", action="store_true", help="不最小化控制台窗口")
    args = ap.parse_args()

    token = secrets.token_hex(3)
    Handler.token = token
    ip = args.host or lan_ip()
    url = f"http://{ip}:{args.port}/?t={token}"

    srv = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    Handler.server_ref = srv

    print("=" * 60)
    print("  手机语音直贴服务已启动")
    print("=" * 60)
    print(f"  手机浏览器打开： {url}")
    print(f"  同 WiFi 下才可用；让手机和电脑连同一个网络。")
    print(f"  电脑上先点一下要输入的框，再在手机上发送。")
    print(f"  停止：手机页面底部按钮，或此处 Ctrl+C")
    print("=" * 60)
    sys.stdout.flush()

    url_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voice_bridge_url.txt")
    with open(url_file, "w", encoding="utf-8") as f:
        f.write(url + "\n")
    print(f"  地址已保存到：{url_file}")
    qr_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voice_bridge_qr.png")
    if make_qr(url, qr_file):
        print(f"  二维码已生成：{qr_file}  （手机扫码即可打开）")
    else:
        print(f"  提示：安装 qrcode 库可自动生成二维码 → pip install qrcode")
    sys.stdout.flush()

    if not args.keep_window:
        threading.Timer(3.0, minimize_console).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
