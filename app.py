"""Loopback-only local desktop service. No third-party runtime dependencies."""

import argparse
import base64
import binascii
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import shutil
import subprocess
import threading
import time
import uuid
import webbrowser

from core.packager import create_zip, sha256
from core.settings import (LANGUAGES, atomic_json, read_glossary, read_settings,
                           validate_glossary, validate_settings)
from core.srt_vtt import MAX_FILE_BYTES, SubtitleError, parse_bytes, read_subtitle
from core.translator import APIEngine, Cancelled, CodexEngine, find_codex, translate_cues

ROOT = Path(__file__).resolve().parent
MAX_REQUEST = 32 * 1024 * 1024
MAX_IMPORT_FILES = 100


def select_subtitles(mode):
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        if mode == "folder":
            return filedialog.askdirectory(parent=root, title="选择剪映作品文件夹")
        return filedialog.askopenfilename(parent=root, title="选择中文字幕",
                                         filetypes=[("字幕文件", "*.srt *.vtt")])
    finally:
        root.destroy()


def _relative_name(value):
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError("导入文件名无效。")
    parts = value.split("/")
    if any(not part or part in {".", ".."} or part.endswith((".", " "))
           or any(ord(c) < 32 or c in '<>:"\\|?*' for c in part)
           or part.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(10)], *[f"LPT{i}" for i in range(10)]}
           for part in parts):
        raise ValueError("导入文件名含有不安全路径。")
    path = PurePosixPath(value)
    if path.suffix.lower() not in {".srt", ".vtt"}:
        raise ValueError("只导入 SRT / VTT 字幕，不读取视频。")
    return path


class Studio:
    def __init__(self, root=ROOT, picker=select_subtitles, engine_factory=None):
        self.root = Path(root).resolve()
        for folder in ("cache", "input", "output", "config"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
        self.token = secrets.token_urlsafe(32)
        self.files = {}
        self.lock = threading.RLock()
        self.picker_lock = threading.Lock()
        self.cancel = threading.Event()
        self.worker = None
        self.last_activity = time.monotonic()
        self.picker = picker
        self.engine_factory = engine_factory
        self.job = {"state": "idle", "done": 0, "total": 0, "current": "等待导入字幕", "logs": [], "results": []}

    def bootstrap(self):
        settings = read_settings(self.root)
        settings["has_api_key"] = bool(settings.pop("api_key"))
        return {"settings": settings, "glossary": read_glossary(self.root), "languages": LANGUAGES,
                "codex_available": bool(find_codex()), "output_dir": str(self.root / "output")}

    def save_settings(self, body):
        with self.lock:
            if self.job["state"] == "running":
                raise ValueError("任务进行中，请先停止再修改设置。")
            if set(body) - {"settings", "glossary", "clear_api_key"} or type(body.get("clear_api_key", False)) is not bool:
                raise ValueError("设置字段无效。")
            settings = validate_settings(body["settings"])
            glossary = validate_glossary(body["glossary"])
            if body.get("clear_api_key"):
                settings["api_key"] = ""
            elif not settings["api_key"]:
                settings["api_key"] = read_settings(self.root)["api_key"]
            atomic_json(self.root / "config" / "settings.json", settings)
            atomic_json(self.root / "data" / "glossary.json", glossary)
        return self.bootstrap()

    def _register(self, path, anchor, native):
        path, anchor = Path(path).absolute(), Path(anchor).resolve()
        if path.resolve() != path or not path.is_relative_to(anchor):
            raise ValueError("字幕路径已变化或超出所选目录。")
        _, cues = read_subtitle(path)
        identifier = uuid.uuid4().hex
        record = {"id": identifier, "name": path.name, "display_path": str(path) if native else str(path.relative_to(anchor)),
                  "cue_count": len(cues), "native": native}
        with self.lock:
            self.files[identifier] = {**record, "path": path, "anchor": anchor}
        return record

    def pick(self, mode):
        if mode not in {"file", "folder"}:
            raise ValueError("选择方式无效。")
        if not self.picker_lock.acquire(blocking=False):
            raise ValueError("选择窗口已经打开。")
        try:
            selected = self.picker(mode)
        finally:
            self.picker_lock.release()
            self.last_activity = time.monotonic()
        if not selected:
            return {"files": []}
        selected = Path(selected).resolve()
        if mode == "file":
            return {"files": [self._register(selected, selected.parent, True)]}
        paths = []
        visited = 0
        for directory, dirs, files in os.walk(selected, followlinks=False):
            visited += 1
            if visited > 10000:
                raise ValueError("目录过大，请只选择具体作品文件夹。")
            dirs[:] = sorted(d for d in dirs if not (Path(directory) / d).is_symlink()
                             and not (Path(directory) / d).is_junction())
            for name in sorted(files):
                path = Path(directory) / name
                if path.suffix.lower() in {".srt", ".vtt"} and not path.is_symlink():
                    paths.append(path)
                    if len(paths) > MAX_IMPORT_FILES:
                        raise ValueError("一次最多选择 100 个字幕文件，请缩小目录。")
        if not paths:
            raise ValueError("所选文件夹没有 SRT / VTT 字幕。")
        return {"files": [self._register(path, selected, True) for path in paths]}

    def import_files(self, body):
        files = body.get("files")
        if not isinstance(files, list) or not 1 <= len(files) <= MAX_IMPORT_FILES:
            raise ValueError("一次请导入 1 到 100 个字幕文件。")
        validated, seen, size = [], set(), 0
        for item in files:
            relative = _relative_name(item.get("relative_path") or item.get("name"))
            key = str(relative).casefold()
            if key in seen:
                raise ValueError("导入文件路径重复。")
            seen.add(key)
            encoded = item.get("data")
            if not isinstance(encoded, str) or len(encoded) > (MAX_FILE_BYTES + 2) // 3 * 4:
                raise ValueError("单个字幕文件不能超过 2 MiB。")
            try:
                data = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("上传内容编码无效。") from None
            size += len(data)
            if size > 24 * 1024 * 1024:
                raise ValueError("一次导入的字幕总量不能超过 24 MiB。")
            parse_bytes(data, relative.suffix)
            validated.append((relative, data))
        anchor = self.root / "input" / uuid.uuid4().hex
        anchor.mkdir()
        result = []
        for relative, data in validated:
            path = anchor.joinpath(*relative.parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(data)
            result.append(self._register(path, anchor, False))
        return {"files": result}

    def _load(self, record):
        path = record["path"]
        if path.resolve() != path or not path.is_relative_to(record["anchor"]):
            raise ValueError("字幕路径已变化，请重新选择。")
        return read_subtitle(path)

    def _offline_tracks(self, record, languages, source_cues):
        result = {}
        parent = record["path"].parent
        for lang in languages:
            candidates = [p for p in parent.iterdir() if p.is_file() and p.stem.casefold() == lang.casefold()
                          and p.suffix.lower() in {".srt", ".vtt"}]
            if not candidates and lang == "zh-CN" and record["path"].stem.casefold() not in {l.casefold() for l in LANGUAGES if l != "zh-CN"}:
                result[lang] = source_cues
                continue
            if len(candidates) != 1:
                raise ValueError(f"{record['name']} 同目录需恰好一个 {lang}.srt 或 {lang}.vtt（当前 {len(candidates)} 个）。")
            candidate = candidates[0]
            if candidate.resolve() != candidate or not candidate.is_relative_to(record["anchor"]):
                raise ValueError("已有译文路径超出授权目录。")
            result[lang] = read_subtitle(candidate)[1]
        return result

    def _engine(self, settings):
        if self.engine_factory:
            return self.engine_factory(settings)
        if settings["engine"] == "codex":
            return CodexEngine(self.root / "cache" / "runs", settings["model"])
        return APIEngine(settings["base_url"], settings["api_key"], settings["model"])

    def start(self, body):
        identifiers, languages = body.get("file_ids"), body.get("languages")
        if (not isinstance(identifiers, list) or not identifiers or any(not isinstance(i, str) for i in identifiers)
                or len(set(identifiers)) != len(identifiers)):
            raise ValueError("请选择至少一个源字幕，不能重复。")
        if (not isinstance(languages, list) or not languages or any(not isinstance(l, str) or l not in LANGUAGES for l in languages)
                or len(set(languages)) != len(languages)):
            raise ValueError("请选择支持的目标语言，不能重复。")
        destination = body.get("destination", "workspace")
        if destination not in {"workspace", "source"}:
            raise ValueError("输出位置无效。")
        with self.lock:
            if self.job["state"] == "running":
                raise ValueError("已有任务运行中。")
            if any(i not in self.files for i in identifiers):
                raise ValueError("字幕未授权或已失效，请重新选择；不接受任意文件路径。")
            records = [dict(self.files[i]) for i in identifiers]
            if destination == "source" and any(not r["native"] for r in records):
                raise ValueError("网页拖入无法取得原路径，请改用系统选择框，或输出到 output/。")
            settings, glossary = read_settings(self.root), read_glossary(self.root)
            self.cancel = threading.Event()
            self.job = {"state": "running", "done": 0, "total": 0, "current": "正在校验字幕…", "logs": [], "results": []}
            self.worker = threading.Thread(target=self._run, args=(records, languages, destination, settings, glossary), daemon=True)
            self.worker.start()
        return self.snapshot()

    def _log(self, message, **changes):
        with self.lock:
            self.job.update(changes)
            self.job["logs"].append(message)
            self.job["logs"] = self.job["logs"][-200:]

    def _run(self, records, languages, destination, settings, glossary):
        try:
            prepared, total = [], 0
            for record in records:
                data, cues = self._load(record)
                tracks = self._offline_tracks(record, languages, cues) if settings["engine"] == "offline" else {}
                total += sum(len(c) for c in tracks.values()) if tracks else len(cues) * len(languages)
                prepared.append((record, data, cues, tracks))
            self._log(f"校验通过：{len(records)} 个源字幕 · {len(languages)} 种语言", total=total)
            engine = self._engine(settings) if settings["engine"] != "offline" and any(l != "zh-CN" for l in languages) else None
            completed = 0
            for record, data, cues, tracks in prepared:
                for lang in languages:
                    if self.cancel.is_set():
                        raise Cancelled("已停止，已完成批次已保存。")
                    current = f"{record['name']} · {LANGUAGES[lang]}"
                    self._log(current + "：开始处理", current=current)
                    if settings["engine"] != "offline":
                        def progress(done, count, cached):
                            self._log(f"{current}：{done}/{count} 条" + ("（缓存 / 原文）" if cached else ""), done=completed + done)
                        tracks[lang] = translate_cues(cues, sha256(data), lang, glossary, engine,
                                                     self.root / "cache", progress, self.cancel)
                    completed += len(tracks[lang])
                    self._log(f"{LANGUAGES[lang]}：{len(tracks[lang])} 条已校验", done=completed)
                if self.cancel.is_set():
                    raise Cancelled("已停止，已完成批次已保存。")
                # Recheck native paths immediately before choosing their output directory.
                if destination == "source":
                    self._load(record)
                output = record["path"].parent if destination == "source" else self.root / "output"
                path = create_zip(tracks, record["name"], sha256(data), output)
                with self.lock:
                    self.job["results"].append({"name": path.name, "path": str(path), "folder": str(path.parent)})
                self._log(f"ZIP 已生成并自检通过：{path.name}")
            self._log("全部完成，可以上传 ZIP。", state="done", current="打包完成 · 自检通过")
        except Cancelled as exc:
            self._log(str(exc), state="cancelled", current="已停止，可从缓存继续")
        except (ValueError, OSError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else "文件读写失败，请检查文件是否存在、被占用或目录是否可写。"
            self._log(message, state="error", current="任务未完成，已保留已完成批次")
        except Exception:
            self._log("任务发生内部错误，已保留已完成批次。", state="error", current="任务未完成")

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.job)

    def open_output(self):
        with self.lock:
            folder = Path(self.job["results"][-1]["folder"]) if self.job["results"] else self.root / "output"
        if folder.resolve() != folder or not folder.is_dir():
            raise ValueError("输出目录已变化。")
        if os.name == "nt":
            os.startfile(str(folder))
        else:
            webbrowser.open(folder.as_uri())
        return {"ok": True}


def create_server(studio):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass  # Never persist tokens, paths, subtitle text or credentials in HTTP logs.

        def _send(self, status, body, content_type="application/json; charset=utf-8"):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _authorized(self):
            authority = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != authority:
                self._send(403, {"error": "拒绝非本机请求。"})
                return False
            origin = self.headers.get("Origin")
            if origin and origin != "http://" + authority:
                self._send(403, {"error": "拒绝跨站请求。"})
                return False
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                self._send(403, {"error": "拒绝跨站请求。"})
                return False
            if self.path.startswith("/api/"):
                token = self.headers.get("X-Studio-Token", "")
                if not secrets.compare_digest(token.encode("utf-8"), studio.token.encode("utf-8")):
                    self._send(403, {"error": "本地会话已失效，请重新双击 launch.pyw。"})
                    return False
                studio.last_activity = time.monotonic()
            return True

        def do_GET(self):
            if not self._authorized():
                return
            assets = {"/": ("index.html", "text/html; charset=utf-8"),
                      "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                      "/style.css": ("style.css", "text/css; charset=utf-8")}
            try:
                if self.path in assets:
                    name, content_type = assets[self.path]
                    self._send(200, (studio.root / "web" / name).read_bytes(), content_type)
                elif self.path == "/api/bootstrap":
                    self._send(200, studio.bootstrap())
                elif self.path == "/api/status":
                    self._send(200, studio.snapshot())
                else:
                    self._send(404, {"error": "接口不存在。"})
            except (ValueError, OSError):
                self._send(500, {"error": "本地配置或界面文件读取失败，请检查文件格式。"})

        def do_POST(self):
            if not self._authorized():
                return
            if not self.path.startswith("/api/"):
                self._send(404, {"error": "接口不存在。"})
                return
            try:
                if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    self._send(415, {"error": "仅接受 JSON 请求。"})
                    return
                length = int(self.headers.get("Content-Length", "-1"))
                if not 0 <= length <= MAX_REQUEST:
                    self._send(413, {"error": "请求过大或长度无效。"})
                    return
                self.connection.settimeout(30)
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("请求不完整。")
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError("请求必须为 JSON 对象。")
                if self.path == "/api/pick":
                    result = studio.pick(body.get("mode"))
                elif self.path == "/api/import":
                    result = studio.import_files(body)
                elif self.path == "/api/settings":
                    result = studio.save_settings(body)
                elif self.path == "/api/start":
                    result = studio.start(body)
                elif self.path == "/api/cancel":
                    studio.cancel.set()
                    result = {"ok": True}
                elif self.path == "/api/open-output":
                    result = studio.open_output()
                elif self.path == "/api/shutdown":
                    studio.cancel.set()
                    result = {"ok": True}
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                else:
                    self._send(404, {"error": "接口不存在。"})
                    return
                self._send(200, result)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                # Only validated user-facing ValueErrors are returned; never echo request bodies.
                message = str(exc) if type(exc) is ValueError or isinstance(exc, SubtitleError) else "请求内容或字幕格式无效。"
                self._send(400, {"error": message})
            except OSError:
                self._send(400, {"error": "文件或目录无法读取 / 写入。"})
            except Exception:
                self._send(500, {"error": "本地操作失败，请重试。"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    return server


def open_app(url):
    candidates = [Path(os.environ.get(key, "")) / "Microsoft/Edge/Application/msedge.exe"
                  for key in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA") if os.environ.get(key)]
    on_path = shutil.which("msedge.exe")
    if on_path:
        candidates.insert(0, Path(on_path))
    for edge in candidates:
        if edge.is_file():
            try:
                subprocess.Popen([str(edge), "--app=" + url, "--window-size=1180,860"],
                                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                return
            except OSError:
                continue
    if not webbrowser.open(url):
        raise RuntimeError("无法打开浏览器。请用 python app.py --no-browser 查看本地地址。")


def main(open_window=True):
    studio = Studio()
    server = create_server(studio)
    url = f"http://127.0.0.1:{server.server_port}/#token={studio.token}"
    # The fragment never travels in HTTP requests or referrers.
    if open_window:
        open_app(url)
    else:
        print("字幕翻译打包器：" + url, flush=True)

    def idle_watch():
        while True:
            time.sleep(5)
            if not studio.picker_lock.locked() and time.monotonic() - studio.last_activity > 180:
                studio.cancel.set()
                server.shutdown()
                return

    threading.Thread(target=idle_watch, daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        studio.cancel.set()
    finally:
        studio.cancel.set()
        if studio.worker:
            studio.worker.join(timeout=125)
        server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="字幕翻译打包器")
    parser.add_argument("--no-browser", action="store_true", help="只打印启动地址，不打开桌面窗口")
    main(open_window=not parser.parse_args().no_browser)
