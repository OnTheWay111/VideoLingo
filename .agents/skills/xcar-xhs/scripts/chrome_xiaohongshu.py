#!/usr/bin/env python3
"""通过隔离的 Chrome 配置和 CDP 使用本机小红书登录态发布视频。"""

import argparse
import contextlib
import base64
import datetime
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from content_policy import strip_preset_ai_disclosure
from candidate_review import file_digest
from media_fingerprints import published_media, read_index
from publication_runtime import SubmissionJournal, execution_lock, atomic_json
from publication_queue import PublicationQueue
from publish_history import PublishedHistory, default_history_path, default_draft_history_path
from xiaohongshu_publisher import (
    attach_note,
    latest_records,
    ensure_publish_available,
    publication_topics,
    record_draft,
    record_result,
    release_plan,
    validate_no_material_source_copy,
    valid_note_url,
)

CHROME_BINARY = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CHROME_DATA = "~/Library/Application Support/Google/Chrome"
PUBLISH_URL = "https://creator.xiaohongshu.com/publish/publish?source=official&from=menu&target=video"
BODY_SELECTOR = "textarea[placeholder*=描述], div[contenteditable=true]"
TOPIC_MENU = "#creator-editor-topic-container"
CHROME_SAFE_STORAGE = "Chrome Safe Storage"
CHROME_EPOCH_OFFSET = 11644473600
XHS_COOKIE_DOMAIN = "xiaohongshu.com"


def free_port():
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def copy_profile(source_dir, target_dir, profile="Default"):
    source = Path(source_dir) / profile
    target = Path(target_dir) / "Default"
    target.mkdir(parents=True, exist_ok=True)
    local_state = Path(source_dir) / "Local State"
    if local_state.is_file():
        shutil.copy2(local_state, Path(target_dir) / "Local State")
    for name in ("Cookies", "Preferences"):
        path = source / name
        if path.is_file():
            shutil.copy2(path, target / name)


def chrome_safe_storage_key():
    """读取钥匙串里的 Chrome Safe Storage 密钥，用于解密 Chrome 的 Cookie 库。"""
    proc = subprocess.run(
        ["security", "find-generic-password", "-s", CHROME_SAFE_STORAGE, "-a", "Chrome", "-w"],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError("读取钥匙串 %s 失败，无法解密小红书登录 Cookie" % CHROME_SAFE_STORAGE)
    return hashlib.pbkdf2_hmac("sha1", proc.stdout.strip().encode(), b"saltysalt", 1003, 16)


def decrypt_cookie_value(encrypted, key, host_key):
    """解密 Chrome v10/v11 Cookie；新版 Chrome 的明文前有 32 字节 host 摘要。"""
    if not encrypted or encrypted[:3] not in (b"v10", b"v11"):
        return None
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    decryptor = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
    data = decryptor.update(encrypted[3:]) + decryptor.finalize()
    pad = data[-1] if data else 0
    if not 1 <= pad <= 16:
        return None
    data = data[:-pad]
    prefix = hashlib.sha256(host_key.encode()).digest()
    if data.startswith(prefix):
        data = data[len(prefix):]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def load_xhs_cookies(profile="Default"):
    """直接解密 Chrome 的 Cookies 库；新版 Chrome 复制配置后不再加载旧 Cookie。"""
    source = Path(os.path.expanduser(CHROME_DATA)) / profile / "Cookies"
    if not source.is_file():
        raise RuntimeError("找不到 Chrome %s 的 Cookies 数据库" % profile)
    key = chrome_safe_storage_key()
    with tempfile.TemporaryDirectory(prefix="xhs-cookies-") as tmp:
        copy = Path(tmp) / "Cookies"
        shutil.copy2(source, copy)
        con = sqlite3.connect(str(copy))
        try:
            rows = con.execute(
                "SELECT host_key, name, value, encrypted_value, path, expires_utc, "
                "is_secure, is_httponly, samesite FROM cookies WHERE host_key LIKE ?",
                ("%" + XHS_COOKIE_DOMAIN,)).fetchall()
        finally:
            con.close()
    cookies = []
    for host, name, plain, encrypted, path, expires, secure, http_only, same_site in rows:
        value = plain or decrypt_cookie_value(encrypted, key, host)
        if not value:
            continue
        cookie = {"name": name, "value": value, "domain": host, "path": path or "/"}
        if secure:
            cookie["secure"] = True
        if http_only:
            cookie["httpOnly"] = True
        if expires:
            cookie["expires"] = round(expires / 1e6 - CHROME_EPOCH_OFFSET)
        if same_site in (0, 1, 2):
            cookie["sameSite"] = {0: "None", 1: "Lax", 2: "Strict"}[same_site]
        cookies.append(cookie)
    return cookies


def login_page(text, url):
    return "短信登录" in text or "/login" in url


def publish_success(text, url):
    success_text = any(value in text for value in ("发布成功", "笔记发布成功", "发布完成"))
    success_url = "/publish/success" in url
    return success_text or success_url


def public_note_url(url):
    return url if valid_note_url(url) else ""


def draft_success(text):
    if any(value in text for value in ("草稿保存成功", "已保存草稿", "保存成功")):
        return True
    return any("草稿箱(%d)" % count in text for count in range(1, 100))


class ChromeSession:
    def __init__(self, profile="Default", headless=False, timeout=180):
        self.profile = profile
        self.headless = headless
        self.timeout = timeout
        self.work = None
        self.proc = None
        self.ws = None
        self.seq = 0
        self.publish_clicked = False
        self.draft_clicked = False
        self.before_submit = None
        self.after_submit = None

    def __enter__(self):
        try:
            return self._start()
        except Exception:
            self.__exit__(*sys.exc_info())
            raise

    def _start(self):
        if sys.platform != "darwin":
            raise RuntimeError("目前仅支持 macOS Chrome")
        try:
            from websocket import create_connection
        except ImportError as exc:
            raise RuntimeError("缺少 websocket-client，请安装到 .venv-xfetch") from exc
        self.work = tempfile.mkdtemp(prefix="xhs-chrome-")
        profile_dir = os.path.join(self.work, "profile")
        copy_profile(os.path.expanduser(CHROME_DATA), profile_dir, self.profile)
        port = free_port()
        cmd = [CHROME_BINARY, "--no-sandbox", "--disable-gpu", "--disable-crashpad", "--disable-dev-shm-usage",
               "--remote-debugging-port=%d" % port, "--user-data-dir=%s" % profile_dir,
               "--no-first-run", "--no-default-browser-check"]
        if self.headless:
            cmd.insert(1, "--headless=new")
        cmd.append("about:blank")
        log_path = os.path.join(self.work, "chrome.log")
        with open(log_path, "w") as log_file:
            self.proc = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT,
                                         start_new_session=True)
        deadline = time.time() + 30
        version = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=2) as resp:
                    version = json.loads(resp.read().decode())
                break
            except Exception:
                time.sleep(0.5)
        if not version:
            raise RuntimeError("隔离 Chrome 的 CDP 启动失败")
        page = None
        for _ in range(20):
            with urllib.request.urlopen("http://127.0.0.1:%d/json/list" % port, timeout=2) as resp:
                targets = json.loads(resp.read().decode())
            page = next((target for target in targets if target.get("type") == "page"), None)
            if page:
                break
            time.sleep(0.5)
        if not page:
            raise RuntimeError("找不到隔离 Chrome 页面")
        self.ws = create_connection(page["webSocketDebuggerUrl"], timeout=30)
        self.call("Page.enable")
        self.call("Runtime.enable")
        version = self.call("Browser.getVersion")
        self.call("Network.enable")
        self.call("Network.setUserAgentOverride", {
            "userAgent": version.get("userAgent", "").replace("HeadlessChrome", "Chrome"),
        })
        count = self.inject_cookies()
        if not count:
            raise RuntimeError("Chrome %s 配置中没有可用的小红书登录 Cookie" % self.profile)
        print("已注入 Chrome 小红书会话（%d 条 Cookie，不输出值）" % count, flush=True)
        return self

    def inject_cookies(self):
        count = 0
        for cookie in load_xhs_cookies(self.profile):
            try:
                if self.call("Network.setCookie", cookie).get("success"):
                    count += 1
            except RuntimeError:
                continue
        return count

    def __exit__(self, exc_type, exc_value, traceback):
        if self.ws:
            self.ws.close()
        if self.proc and self.proc.poll() is None:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        if self.work:
            shutil.rmtree(self.work, ignore_errors=True)

    def call(self, method, params=None):
        self.seq += 1
        current = self.seq
        self.ws.send(json.dumps({"id": current, "method": method, "params": params or {}}))
        while True:
            message = json.loads(self.ws.recv())
            if message.get("id") == current:
                if "error" in message:
                    raise RuntimeError("CDP %s: %s" % (method, message["error"].get("message")))
                return message.get("result") or {}

    def evaluate(self, expression):
        result = self.call("Runtime.evaluate", {
            "expression": expression, "returnByValue": True, "awaitPromise": True,
        })
        remote = result.get("result") or {}
        if remote.get("subtype") == "error":
            raise RuntimeError(remote.get("description") or "页面脚本执行失败")
        return remote.get("value")

    def page_state(self):
        value = self.evaluate(
            "JSON.stringify({url:location.href,text:document.body?document.body.innerText:''})")
        return json.loads(value or "{}")

    def publish_controls(self):
        value = self.evaluate(
            "JSON.stringify(Array.from(document.querySelectorAll('*')).filter("
            "element => (element.textContent || '').includes('发布') && element.textContent.trim().length <= 20).slice(0, 60).map("
            "element => ({tag: element.tagName, className: String(element.className),"
            " text: element.textContent.trim().slice(0, 100), disabled: String(element.disabled)})))")
        return json.loads(value or "[]")

    def navigate_publish(self):
        self.call("Page.navigate", {"url": PUBLISH_URL})
        deadline = time.time() + 45
        while time.time() < deadline:
            state = self.page_state()
            if login_page(state.get("text", ""), state.get("url", "")):
                raise RuntimeError("复制后的 Chrome 会话仍停留在小红书登录页")
            if "上传视频" in state.get("text", ""):
                return
            time.sleep(1)
        raise RuntimeError("小红书上传页加载超时")

    def screenshot(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        result = self.call("Page.captureScreenshot", {"format": "png"})
        path.write_bytes(base64.b64decode(result["data"]))

    def upload(self, video_file):
        self.call("DOM.enable")
        document = self.call("DOM.getDocument", {"depth": -1})
        result = self.call("DOM.querySelector", {
            "nodeId": document["root"]["nodeId"], "selector": "input[type=file]",
        })
        if not result.get("nodeId"):
            raise RuntimeError("找不到小红书视频上传控件")
        self.call("DOM.setFileInputFiles", {
            "nodeId": result["nodeId"], "files": [video_file],
        })

    def insert_text(self, selector, text):
        escaped = json.dumps(selector)
        found = self.evaluate("Boolean(document.querySelector(%s))" % escaped)
        if not found:
            raise RuntimeError("找不到发布输入框：%s" % selector)
        self.evaluate("document.querySelector(%s).focus()" % escaped)
        self.call("Input.insertText", {"text": text})

    def dismiss_topic_suggestions(self):
        for event_type in ("keyDown", "keyUp"):
            self.call("Input.dispatchKeyEvent", {
                "type": event_type, "key": "Escape", "code": "Escape",
                "windowsVirtualKeyCode": 27,
            })

    def topic_suggestions_visible(self):
        return bool(self.evaluate(
            f"Array.from(document.querySelectorAll('{TOPIC_MENU} .item'))"
            ".some(item => item.getClientRects().length > 0)"))

    def editor_topics(self):
        return self.evaluate("""(() => {
            const editor = document.querySelector(%s);
            return Array.from(editor.querySelectorAll('a.tiptap-topic[data-topic]'), node => {
                try {
                    const name = JSON.parse(node.dataset.topic).name;
                    return typeof name === 'string' ? '#' + name.trim() : null;
                } catch {
                    return null;
                }
            });
        })()""" % json.dumps(BODY_SELECTOR)) or []

    def add_brand_topic(self, topic):
        opened = self.evaluate("""(() => {
            const button = document.querySelector('button.contentBtn.topic-btn');
            if (!button || button.disabled || !button.getClientRects().length) return false;
            button.click();
            return true;
        })()""")
        if not opened:
            self.insert_text(BODY_SELECTOR, "#")
        self.insert_text(BODY_SELECTOR, topic[1:])
        suggestion = """Array.from(document.querySelectorAll(%s)).find(item =>
            item.getClientRects().length && item.firstElementChild?.textContent.trim() === %s)
        """ % (json.dumps(TOPIC_MENU + " .item"), json.dumps(topic))
        deadline = time.monotonic() + min(self.timeout, 12)
        clicked = False
        while time.monotonic() < deadline:
            if clicked:
                if self.editor_topics().count(topic) == 1:
                    return
            else:
                clicked = self.click_element_center(suggestion)
            time.sleep(0.25)
        raise RuntimeError("小红书未确认独立品牌话题 %s，未执行提交" % topic)

    def fill_description(self, plan):
        topic = plan["brand_topic"]
        description, separator, topic_line = plan["full_text"].rpartition("\n\n")
        if not separator or topic_line != " ".join(plan["topics"]):
            raise ValueError("发布计划的正文与话题列表不一致")
        self.insert_text(BODY_SELECTOR, description + "\n\n")
        self.focus_description_end()
        self.add_brand_topic(topic)
        remaining = plan["topics"][1:]
        if remaining:
            self.focus_description_end()
            self.insert_text(BODY_SELECTOR, " " + " ".join(remaining))
        self.dismiss_topic_suggestions()

    def focus_description_end(self):
        self.evaluate("""(() => {
            const editor = document.querySelector(%s);
            editor.focus();
            const tail = editor.lastElementChild;
            const selection = window.getSelection();
            selection.selectAllChildren(tail?.matches('p') ? tail : editor);
            selection.collapseToEnd();
        })()""" % json.dumps(BODY_SELECTOR))

    def verify_content(self, plan):
        title = self.evaluate("document.querySelector('input[placeholder*=标题]').value")
        if title != plan["title"]:
            raise RuntimeError("标题复核不一致，未点击发布")
        body = self.evaluate(
            "(() => { const element = document.querySelector(%s);"
            " return element ? (element.value ?? element.innerText ?? '') : ''; })()"
            % json.dumps(BODY_SELECTOR)) or ""
        topic = plan.get("brand_topic")
        if topic:
            if self.editor_topics().count(topic) != 1:
                raise RuntimeError("独立品牌话题 %s 复核失败，未执行提交" % topic)
            body = body.replace(topic + "[话题]#", topic)
        # 平台会把已识别话题就地渲染成“#话题[话题]#”切片，复核前统一去掉该标记。
        body = body.replace("[话题]#", "")
        expected = plan.get("full_text")
        if expected is None:  # 兼容旧调用，但仍检查完整正文。
            expected = "\n".join([plan["body"], " ".join(plan["topics"])])
        # 编辑器会重排换行、插入不间断空格，并可能把品牌话题切片粘在正文末字后，
        # 因此按“去空白后的文本完全一致”复核，仍能发现缺字、截断或重复。
        if "".join(body.split()) != "".join(expected.split()):
            raise RuntimeError("正文或话题全文复核不一致，未点击发布")

    def editor_present(self):
        return self.evaluate("Boolean(document.querySelector('input[placeholder*=标题]'))")

    def publish_backend_node(self, button_name="发布"):
        result = self.call("Accessibility.getFullAXTree")
        for node in result.get("nodes", []):
            role = (node.get("role") or {}).get("value")
            name = ((node.get("name") or {}).get("value") or "").strip()
            disabled = any(
                prop.get("name") == "disabled" and (prop.get("value") or {}).get("value") is True
                for prop in node.get("properties", [])
            )
            if not node.get("ignored") and role == "button" and name == button_name and not disabled:
                return node.get("backendDOMNodeId")
        return None

    def publish_enabled(self, button_name="发布"):
        return self.publish_backend_node(button_name) is not None

    def wait_for_upload(self, button_name="发布"):
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            state = self.page_state()
            uploading = any(value in state.get("text", "") for value in ("上传中", "视频上传中"))
            if (self.editor_present() and self.publish_enabled(button_name) and not uploading
                    and not self.topic_suggestions_visible()):
                return
            time.sleep(2)
        raise RuntimeError("视频上传或转码等待超时，未执行后续操作")

    def pk_cover_state(self):
        """读取 PK 封面开关状态；封面面板未渲染时 present=False。"""
        return self.evaluate("""(() => {
            const root = document.querySelector('.pk-cover-panel-switch')
                || document.querySelector('.pk-cover-switch-trigger');
            if (!root || !root.getClientRects().length) return {present: false};
            const simulator = root.querySelector('.d-switch-simulator') || root;
            const checkbox = root.querySelector('input[type=checkbox]');
            const switchElement = root.matches('[role=switch]') ? root : root.querySelector('[role=switch]');
            const ariaChecked = switchElement?.getAttribute('aria-checked');
            const on = ariaChecked === null || ariaChecked === undefined
                ? (checkbox?.checked ?? simulator.classList.contains('checked'))
                : ariaChecked === 'true';
            return {present: true, on};
        })()""")

    def input_click(self, x, y):
        """在视口坐标发送真实鼠标按下和释放。"""
        for event_type in ("mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", {
                "type": event_type, "x": x, "y": y,
                "button": "left", "clickCount": 1,
            })

    def click_element_center(self, element_expression):
        """把元素滚动到视口内并发送真实鼠标点击。"""
        point = self.evaluate("""(() => {
            const element = (%s);
            if (!element || !element.getClientRects().length) return null;
            element.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
            const rect = element.getBoundingClientRect();
            const x = rect.x + rect.width / 2;
            const y = rect.y + rect.height / 2;
            return element.contains(document.elementFromPoint(x, y)) ? {x, y} : null;
        })()""" % element_expression)
        if not point:
            return False
        self.input_click(point["x"], point["y"])
        return True

    def dismiss_guides(self):
        """关闭可能遮挡发布按钮的新手引导或浮层。"""
        return self.evaluate("""(() => {
            const labels = ['我知道了', '知道了', '跳过', '我知道了，开始发布'];
            let closed = false;
            for (const element of document.querySelectorAll(
                    'button, [role=button], .d-button, [class*=close], [class*=Close]')) {
                if (!element.getClientRects().length) continue;
                const text = (element.innerText || '').trim();
                if (!labels.includes(text)) continue;
                element.click();
                closed = true;
            }
            return closed;
        })()""")

    def publish_click_point(self, backend_node):
        """在视口坐标定位发布按钮，并确认点击点确实命中按钮而不是遮罩。"""
        object_id = (self.call("DOM.resolveNode", {"backendNodeId": backend_node})
                     .get("object", {}).get("objectId"))
        if not object_id:
            return None
        return self.call("Runtime.callFunctionOn", {
            "objectId": object_id,
            "functionDeclaration": """function () {
                this.scrollIntoView({block: 'center', inline: 'center'});
                const rect = this.getBoundingClientRect();
                const x = rect.x + rect.width / 2;
                const y = rect.y + rect.height / 2;
                const hit = document.elementFromPoint(x, y);
                const root = this.getRootNode ? this.getRootNode() : null;
                const host = root && root.host;
                // 按钮可能位于自定义元素（如 xhs-publish-btn）的 Shadow DOM 内，
                // elementFromPoint 只会返回宿主节点，需要一并视为命中。
                const inside = Boolean(hit) && (hit === this || this.contains(hit)
                    || (host && (host === hit || hit.contains(host))));
                return {x: x, y: y, width: rect.width, height: rect.height,
                        blocker: hit ? (hit.tagName + '|' + String(hit.className || '').slice(0, 80)) : '',
                        hit: inside};
            }""",
            "returnByValue": True,
        }).get("result", {}).get("value")

    def enable_pk_cover(self):
        """打开 PK 封面开关，让平台自动挑选更优封面；返回是否确认已开启。"""
        deadline = time.monotonic() + min(self.timeout, 12)
        clicked = False
        while time.monotonic() < deadline:
            state = self.pk_cover_state()
            if state.get("on"):
                return True
            if state.get("present") and not clicked:
                guide_closed = self.evaluate("""(() => {
                    const guide = document.querySelector('.pk-cover-guide');
                    const close = document.querySelector('.pk-cover-guide-close')
                        || Array.from(guide?.querySelectorAll('button') || [])
                            .find(button => button.innerText.trim() === '我知道了');
                    if (close?.getClientRects().length) {
                        close.click();
                        return false;
                    }
                    return !guide?.getClientRects().length;
                })()""")
                if guide_closed:
                    clicked = self.click_element_center("""
                        document.querySelector('.pk-cover-switch-trigger') ||
                        document.querySelector('.pk-cover-panel-switch .d-switch-simulator')
                    """)
            time.sleep(0.25)
        return False

    def click_publish(self, button_name="发布"):
        backend_node = self.publish_backend_node(button_name)
        if not backend_node:
            raise RuntimeError("按钮不可用：%s" % button_name)
        point = self.publish_click_point(backend_node)
        for _ in range(3):
            if point and point.get("hit"):
                break
            self.dismiss_guides()
            time.sleep(0.4)
            point = self.publish_click_point(backend_node)
        if not point or not point.get("hit"):
            # 命中遮罩时直接失败，不写 submitting 日志，避免被误记为待确认。
            raise RuntimeError("发布按钮被遮挡，未执行提交：%s"
                               % ((point or {}).get("blocker") or "无法定位按钮"))
        # 落盘后才发送事件；响应丢失也按结果待确认处理。
        if self.before_submit:
            self.before_submit()
        if button_name == "发布":
            self.publish_clicked = True
        else:
            self.draft_clicked = True
        self.input_click(point["x"], point["y"])

    def prepare_plan(self, out_dir, plan, action="publish"):
        if not plan.get("brand_topic"):
            raise ValueError("发布计划缺少独立品牌话题")
        self.navigate_publish()
        self.upload(plan["video_file"])
        deadline = time.time() + self.timeout
        while not self.editor_present():
            if time.time() > deadline:
                raise RuntimeError("上传后未出现标题编辑页")
            time.sleep(1)
        self.insert_text("input[placeholder*=标题]", plan["title"])
        self.fill_description(plan)
        self.wait_for_upload("暂存离开" if action == "draft" else "发布")
        if action == "publish" and not self.enable_pk_cover():
            raise RuntimeError("未确认 PK 封面已开启，未点击发布")
        self.verify_content(plan)
        self.screenshot(Path(out_dir) / "browser" / ("%s_before.png" % plan["source_id"]))

    def discover_public_note_url(self):
        value = self.evaluate(
            "JSON.stringify(Array.from(document.querySelectorAll('a[href]')).map("
            "element => element.href).filter(url => url.startsWith("
            "'https://www.xiaohongshu.com/explore/') || url.startsWith("
            "'https://www.xiaohongshu.com/discovery/item/')))")
        urls = json.loads(value or "[]")
        return next((url for url in urls if public_note_url(url)), "")

    def lookup_public_note(self, title):
        """后台精确标题唯一匹配；只取页面实际公开链接，缺失时不猜测 ID。"""
        self.call("Page.navigate", {"url": "https://creator.xiaohongshu.com/new/note-manager"})
        self.call("Page.bringToFront")
        deadline = time.monotonic() + min(self.timeout, 30)
        while time.monotonic() < deadline:
            state = self.page_state()
            if login_page(state.get("text", ""), state.get("url", "")):
                raise RuntimeError("公开链接补查需要重新登录小红书")
            candidates = self.evaluate("""(() => {
                const title = TITLE;
                const matches = Array.from(document.querySelectorAll('*')).filter(e =>
                    e.children.length === 0 && (e.innerText || '').trim() === title);
                return matches.map(e => {
                    const container = e.closest('a[href], article, [role=listitem], [data-note-id], .note-item, .note-card');
                    for (const node of (container ? [container] : [])) {
                        const links = Array.from(node.querySelectorAll('a[href]'));
                        if (node.matches('a[href]')) links.push(node);
                        const urls = [...new Set(links.map(a => a.href).filter(url =>
                            url.startsWith('https://www.xiaohongshu.com/explore/') ||
                            url.startsWith('https://www.xiaohongshu.com/discovery/item/')))];
                        if (urls.length) return {title, urls};
                    }
                    const cover = container && container.querySelector('.note-card__cover');
                    if (cover) {
                        cover.scrollIntoView({block: 'center'});
                        const r = cover.getBoundingClientRect();
                        return {title, urls: [], cover: {x: r.x + r.width / 2, y: r.y + r.height / 2}};
                    }
                    return {title, urls: []};
                });
            })()""".replace('TITLE', json.dumps(title))) or []
            if len(candidates) > 1:
                return ""
            if len(candidates) == 1:
                if candidates[0].get('title') != title:
                    return ''
                urls = list(dict.fromkeys(public_note_url(url) for url in candidates[0].get('urls', [])))
                urls = [url for url in urls if url]
                if len(urls) == 1:
                    return urls[0]
                if len(urls) > 1:
                    return ""
                if candidates[0].get('cover'):
                    return self.open_public_note(candidates[0]['cover'])
            if not candidates:
                self.evaluate("""(() => {
                    const scroller = document.querySelector('div.content');
                    if (scroller) scroller.scrollTop = scroller.scrollHeight;
                })()""")
            time.sleep(1)
        return ""

    def open_public_note(self, position):
        """读取精确匹配卡片实际打开的公开地址，不从笔记 ID 拼接。"""
        before = {target['targetId'] for target in
                  self.call('Target.getTargets').get('targetInfos', [])}
        for event in ('mousePressed', 'mouseReleased'):
            self.call('Input.dispatchMouseEvent', {
                'type': event, 'x': position['x'], 'y': position['y'],
                'button': 'left', 'clickCount': 1,
            })
        deadline = time.monotonic() + min(self.timeout, 10)
        opened = []
        try:
            while time.monotonic() < deadline:
                opened = [target for target in self.call('Target.getTargets').get('targetInfos', [])
                          if target['targetId'] not in before and target.get('type') == 'page']
                if len(opened) > 1:
                    return ''
                if len(opened) == 1:
                    url = public_note_url(opened[0].get('url'))
                    if url:
                        return url
                time.sleep(0.2)
            return ''
        finally:
            for target in opened:
                self.call('Target.closeTarget', {'targetId': target['targetId']})

    def publish_plan(self, out_dir, plan):
        self.publish_clicked = False
        self.prepare_plan(out_dir, plan)
        self.click_publish()
        start = time.time()
        deadline = start + 60
        retried = False
        state = self.page_state()
        while time.time() < deadline:
            state = self.page_state()
            if publish_success(state.get("text", ""), state.get("url", "")):
                after = Path(out_dir) / "browser" / ("%s_after.png" % plan["source_id"])
                result = {"status": "published", "note_url": public_note_url(state.get("url", "")),
                          "result_url": state.get("url", "")}
                if self.after_submit:
                    self.after_submit(result)
                try:
                    self.screenshot(after)
                except Exception:
                    pass
                return result
            # 首屏可能被刚出现的 PK 封面引导浮层拦截；仍在编辑页说明未提交，可再点一次。
            if not retried and time.time() - start > 8 and self.editor_present():
                self.dismiss_guides()
                time.sleep(0.6)
                try:
                    self.click_publish()
                except RuntimeError:
                    pass
                retried = True
                try:
                    self.screenshot(Path(out_dir) / "browser" / ("%s_retry.png" % plan["source_id"]))
                except Exception:
                    pass
            time.sleep(2)
        after = Path(out_dir) / "browser" / ("%s_unconfirmed.png" % plan["source_id"])
        self.screenshot(after)
        return {"status": "unconfirmed", "note_url": public_note_url(state.get("url", "")),
                "result_url": state.get("url", "")}

    def draft_plan(self, out_dir, plan):
        self.draft_clicked = False
        self.prepare_plan(out_dir, plan, "draft")
        self.click_publish("暂存离开")
        deadline = time.time() + 60
        state = self.page_state()
        while time.time() < deadline:
            state = self.page_state()
            if draft_success(state.get("text", "")):
                after = Path(out_dir) / "browser" / ("%s_draft.png" % plan["source_id"])
                result = {"status": "draft_saved", "result_url": state.get("url", "")}
                if self.after_submit:
                    self.after_submit(result)
                try:
                    self.screenshot(after)
                except Exception:
                    pass
                return result
            time.sleep(2)
        after = Path(out_dir) / "browser" / ("%s_draft_unconfirmed.png" % plan["source_id"])
        self.screenshot(after)
        return {"status": "unconfirmed_draft", "result_url": state.get("url", "")}


def load_plans(out_dir, only=None):
    out_dir = Path(out_dir)
    path = out_dir / "xiaohongshu_publish_plan.json"
    if not path.is_file():
        raise ValueError("找不到发布计划；请先运行 xiaohongshu_publisher.py plan")
    plan = json.loads(path.read_text())
    action = plan.get("action")
    if plan.get("status") != "ready" or action not in ("publish", "draft"):
        raise ValueError("计划必须明确使用发布或草稿动作：%s" % path)
    if only and str(plan.get("source_id")) != str(only):
        raise ValueError("--only 只能核对当前计划，不能绕过队列选择其他素材")
    validate_no_material_source_copy(plan.get("full_text"))
    if "full_text" in plan:
        plan["full_text"] = strip_preset_ai_disclosure(plan["full_text"])
    if "ai_disclosure" in plan:
        plan["ai_disclosure"] = strip_preset_ai_disclosure(plan["ai_disclosure"])
    if plan.get("brand") and "topics" in plan and "full_text" in plan:
        description, separator, topic_line = plan["full_text"].rpartition("\n\n")
        if not separator or topic_line.split() != plan["topics"]:
            raise ValueError("发布计划的正文与话题列表不一致")
        topics = publication_topics(plan["brand"], plan["topics"])
        plan.update(topics=topics, brand_topic=topics[0],
                    full_text=description + "\n\n" + " ".join(topics))
    if not Path(plan["video_file"]).is_file():
        raise ValueError("计划视频不存在：%s" % plan["video_file"])
    return [plan]


def recover_submission(history):
    """恢复已确认结果；未知提交按素材隔离，不重发，也不阻断其他素材。"""
    journal = SubmissionJournal(history.path)
    for path, archived in journal.unresolved_archives():
        source_id = archived['plan']['source_id']
        latest = next((r for r in reversed(history.records())
                       if str(r.get('source_id')) == str(source_id)), None)
        if latest and latest.get('status') == 'failed':
            PublicationQueue(history_path=history.path).release(source_id, allow_unconfirmed=True)
            atomic_json(path, {**archived, 'resolution': 'failed'})
        elif latest and latest.get('status') == 'published':
            PublicationQueue(history_path=history.path).complete(source_id, 'published', latest.get('note_url', ''))
            atomic_json(path, {**archived, 'resolution': 'published'})
    attempt = journal.read()
    if not attempt or attempt['status'] == 'recorded':
        return
    plan, out_dir = attempt['plan'], attempt['out_dir']
    if attempt['status'] == 'confirmed':
        result = attempt['result']
        if plan['action'] == 'draft':
            record_draft(out_dir, result['status'], result.get('result_url', ''), plan=plan)
        else:
            record_result(out_dir, history, result['status'], result.get('note_url', ''),
                          result.get('result_url', ''), plan=plan)
        journal.write('recorded', plan, out_dir, result=result)
        return
    if attempt['status'] != 'submitting':
        raise ValueError('未知提交日志状态，停止发布')
    if plan['action'] == 'draft':
        drafts = PublishedHistory(default_draft_history_path())
        latest = next((r for r in reversed(drafts.records())
                       if str(r.get('source_id')) == str(plan['source_id'])), None)
        if (latest and latest.get('status') in ('draft_saved', 'failed')
                and latest.get('recorded_at', '')[:19] >= attempt['updated_at'][:19]):
            journal.write('recorded', plan, out_dir, resolution=latest['status'])
            return
        if not latest or latest.get('status') != 'unconfirmed_draft':
            record_draft(out_dir, 'unconfirmed_draft', plan=plan)
        raise RuntimeError('草稿提交结果待确认，必须先核验草稿箱并登记 draft_saved 或 resolve 为 failed；不得重复提交')
    latest = next((r for r in reversed(history.records())
                   if str(r.get('source_id')) == str(plan['source_id'])), None)
    if latest and latest.get('status') == 'failed' and (
            latest.get('recorded_at', '')[:19] >= attempt['updated_at'][:19]):
        PublicationQueue(history_path=history.path).release(plan['source_id'], allow_unconfirmed=True)
        journal.write('recorded', plan, out_dir, resolution='failed')
        return
    if latest and latest.get('status') == 'published':
        record_result(out_dir, history, 'published', latest.get('note_url', ''),
                      latest.get('result_url', ''), plan=plan)
        journal.write('recorded', plan, out_dir, resolution='published')
        return
    journal.archive_unconfirmed(attempt)
    if not latest or latest.get('status') != 'unconfirmed':
        record_result(out_dir, history, 'unconfirmed', plan=plan)
    else:
        PublicationQueue(history_path=history.path).complete(plan['source_id'], 'unconfirmed')
    journal.write('recorded', plan, out_dir, resolution='unconfirmed')


def recover_note_urls(chrome, out_dir, history, source_id=None):
    """只为已确认发布的记录补链接，不把标题匹配当成提交成功证据。"""
    unresolved = []
    for record in latest_records(history.records()):
        if source_id is not None and str(record.get('source_id')) != str(source_id):
            continue
        if record.get('status') != 'published' or record.get('note_url'):
            continue
        try:
            url = chrome.lookup_public_note(record['title'])
            # 公开地址不能属于另一条已登记内容。
            if url and any(r.get('note_url') == url and r.get('source_id') != record['source_id']
                           for r in latest_records(history.records())):
                url = ''
            if url:
                attach_note(out_dir, history, record['source_id'], url)
                continue
            reason = '后台没有唯一匹配的公开链接'
        except Exception as exc:
            reason = str(exc)
        unresolved.append({'source_id': record['source_id'], 'title': record['title'], 'reason': reason})
    return unresolved


def release_unsubmitted(out_dir, history):
    """启动/导航失败也释放计划，但绝不释放已经开始提交的候选。"""
    attempt = SubmissionJournal(history.path).read()
    if attempt and attempt['status'] in ('submitting', 'confirmed'):
        return
    try:
        release_plan(out_dir, history)
    except (OSError, ValueError, KeyError):
        pass


def run(out_dir, history, profile, headless, only=None, preflight=False, timeout=180,
        sleep_fn=time.sleep):
    with execution_lock(history.path, profile):
        if not preflight:
            recover_submission(history)
        try:
            return run_locked(out_dir, history, profile, headless, only, preflight, timeout, sleep_fn)
        except Exception:
            release_unsubmitted(out_dir, history)
            raise


def run_locked(out_dir, history, profile, headless, only=None, preflight=False, timeout=180,
               sleep_fn=time.sleep, session=None):
    plans = load_plans(out_dir, only)
    if not preflight:
        PublicationQueue(history_path=history.path).ensure_not_held(plan['source_id'] for plan in plans)
    results = []
    context = contextlib.nullcontext(session) if session is not None else ChromeSession(profile, headless, timeout)
    with context as chrome:
        chrome.navigate_publish()
        print("Chrome 小红书登录态与上传页验证通过", flush=True)
        if preflight:
            return {"status": "ready", "published": 0, "results": []}
        for plan in plans:
            if plan["action"] == "publish":
                ensure_publish_available(history, plan["source_id"], plan["title"])
            match = history.check(plan["source_id"], plan["title"])
            if match:
                print("跳过已发布或待确认：%s" % plan["title"], flush=True)
                results.append({"source_id": plan["source_id"], "title": plan["title"],
                                "status": "skipped", "match": match})
                continue
            atomic_json(Path(out_dir) / "xiaohongshu_publish_plan.json", plan)
            action = plan["action"]
            if action == "publish":
                ensure_publish_available(history)
                known = published_media(read_index(history.path))
                if known and file_digest(plan['video_file']) in known:
                    raise ValueError('该视频文件已发布，禁止重复上传')
            chrome.publish_clicked = False
            chrome.draft_clicked = False
            journal = SubmissionJournal(history.path)
            chrome.before_submit = lambda: journal.write('submitting', plan, out_dir)
            chrome.after_submit = lambda result: journal.write('confirmed', plan, out_dir, result=result)
            print("开始%s：%s" % ("发布" if action == "publish" else "保存草稿", plan["title"]), flush=True)
            try:
                if action == "draft":
                    result = chrome.draft_plan(out_dir, plan)
                    receipt = record_draft(out_dir, result["status"], result.get("result_url", ""), plan=plan)
                else:
                    result = chrome.publish_plan(out_dir, plan)
                    receipt = record_result(out_dir, history, result["status"], result.get("note_url", ""),
                                            result.get("result_url", ""), plan=plan)
                if result['status'] in ('published', 'draft_saved'):
                    journal.write('recorded', plan, out_dir, result=result)
                if result['status'] == 'published' and not result.get('note_url'):
                    pending = recover_note_urls(chrome, out_dir, history, source_id=plan["source_id"])
                    result['note_url_pending'] = bool(pending)
                    match = history.check(plan['source_id'])
                    if match and match.get('note_url'):
                        result['note_url'] = match['note_url']
                        receipt = attach_note(out_dir, history, plan['source_id'], match['note_url'])
                results.append({"source_id": plan["source_id"], "title": plan["title"],
                                "note_url_pending": result.get('note_url_pending', False),
                                "status": result["status"], "note_url": result.get("note_url", ""),
                                "result_url": result.get("result_url", ""), "receipt": receipt})
                if result["status"] not in ("published", "draft_saved"):
                    print("结果待确认，停止后续操作：%s" % plan["title"], flush=True)
                    break
                print("操作成功：%s" % plan["title"], flush=True)
                sleep_fn(3)
            except Exception as exc:
                try:
                    debug_dir = Path(out_dir) / "browser"
                    debug_dir.mkdir(parents=True, exist_ok=True)
                    state = chrome.page_state()
                    state["publish_controls"] = chrome.publish_controls()
                    (debug_dir / ("%s_error.json" % plan["source_id"])).write_text(
                        json.dumps(state, ensure_ascii=False, indent=2) + "\n")
                    chrome.screenshot(debug_dir / ("%s_error.png" % plan["source_id"]))
                except Exception:
                    pass
                attempt = journal.read()
                if (attempt and attempt['plan']['source_id'] == plan['source_id']
                        and attempt['status'] in ('confirmed', 'recorded')
                        and attempt.get('result', {}).get('status') in ('published', 'draft_saved')):
                    # 成功已落盘，即使后续写历史失败也不能降级成未确认。
                    raise
                if chrome.publish_clicked:
                    status = "unconfirmed"
                    receipt = record_result(out_dir, history, "unconfirmed")
                elif chrome.draft_clicked:
                    status = "unconfirmed_draft"
                    receipt = record_draft(out_dir, "unconfirmed_draft")
                else:
                    status = "error"
                    receipt = None
                    if action == "publish":
                        release_plan(out_dir, history)
                results.append({"source_id": plan["source_id"], "title": plan["title"],
                                "status": status, "receipt": receipt, "error": str(exc)})
                print("%s：%s；停止后续操作" % (status, str(exc)), flush=True)
                break
    summary = {
        "status": "complete" if len(results) == len(plans) and all(
            item["status"] in ("published", "draft_saved", "skipped") for item in results) else "incomplete",
        "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "published": sum(item["status"] == "published" for item in results),
        "draft_saved": sum(item["status"] == "draft_saved" for item in results),
        "unconfirmed": sum(item["status"] in ("unconfirmed", "unconfirmed_draft") for item in results),
        "skipped": sum(item["status"] == "skipped" for item in results),
        "results": results,
    }
    (Path(out_dir) / "chrome_publication_status.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return summary


CHROME_PROFILE = "Default"


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True)
    parser.add_argument("--history-file", default=str(default_history_path()))
    parser.add_argument("--browser-profile", default=CHROME_PROFILE,
                        help="Chrome Profile；默认固定为 Default")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--only", help="只发布指定原帖 ID")
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--timeout", type=int, default=180)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    out_dir = Path(args.out).resolve()
    try:
        summary = run(out_dir, PublishedHistory(args.history_file), args.browser_profile,
                      args.headless, args.only, args.preflight_only, args.timeout)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary["status"] in ("ready", "complete") else 2
    except (OSError, RuntimeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        parser.exit(1, "错误: %s\n" % exc)


if __name__ == "__main__":
    sys.exit(main())
