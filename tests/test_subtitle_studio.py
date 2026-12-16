"""All fixtures stay inside this workspace; no real model/network calls."""

import base64
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
import zipfile

import app
from core import packager, translator
from core.packager import PackageError, create_zip, sha256, verify_zip
from core.settings import DEFAULT_SETTINGS, atomic_json, read_glossary, read_settings, validate_glossary, validate_settings
from core.srt_vtt import (MAX_CUES, MAX_FILE_BYTES, Cue, SubtitleError, clean_text,
                          decode_subtitle, parse_bytes, read_subtitle, to_vtt)
from core.translator import (APIEngine, Cancelled, CodexEngine, TranslationError,
                             build_prompt, translate_cues, validate_translation)

ROOT = Path(__file__).resolve().parents[1]
SRT = "1\n00:00:00,000 --> 00:00:02,500\n欢迎来到示例课程。\n\n2\n00:00:03,000 --> 00:00:04,000\n现在开始第二节。\n".encode("utf-8")


def many_cues(count=85):
    return [Cue(i + 1, i * 2000, i * 2000 + 1500, f"标题 {i + 1}") for i in range(count)]


class TempCase(unittest.TestCase):
    def setUp(self):
        base = ROOT / ".test-tmp"
        base.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base, prefix="test-")
        self.root = Path(self.temp.name).resolve()
        self.assertTrue(self.root.is_relative_to(base.resolve()))
        self.addCleanup(self.temp.cleanup)

    def studio(self, **kwargs):
        (self.root / "data").mkdir(exist_ok=True)
        atomic_json(self.root / "data/glossary.json", [])
        (self.root / "web").mkdir(exist_ok=True)
        for name in ("index.html", "style.css", "app.js"):
            shutil.copyfile(ROOT / "web" / name, self.root / "web" / name)
        return app.Studio(self.root, **kwargs)


class SubtitleTests(TempCase):
    def test_srt_multiline_and_crlf(self):
        raw = b"8\r\n00:00:01,020 --> 00:00:02,500\r\nfirst\r\nsecond\r\n"
        cues = parse_bytes(raw)
        self.assertEqual(cues, [Cue(8, 1020, 2500, "first\nsecond")])
        path = self.root / "test.SRT"
        path.write_bytes(raw)
        self.assertEqual(read_subtitle(path), (raw, cues))

    def test_bom_utf8_gbk_and_gb18030(self):
        for encoding in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
            with self.subTest(encoding=encoding):
                self.assertEqual(parse_bytes(SRT.decode().encode(encoding))[0].text, "欢迎来到示例课程。")
        extended = SRT.decode().replace("欢迎", "𠮷的")
        self.assertIn("𠮷", parse_bytes(extended.encode("gb18030"))[0].text)

    def test_invalid_encoding_and_extension(self):
        with self.assertRaises(SubtitleError):
            decode_subtitle(b"\xff\xff")
        with self.assertRaises(SubtitleError):
            parse_bytes(SRT, ".mp4")

    def test_vtt_header_identifiers_comments_styles_and_positions(self):
        raw = ("WEBVTT example\nKind: captions\n\nNOTE note\nignored\n\nSTYLE\n::cue {color:red}\n\n"
               "REGION\nid:r1\n\nintro-name\n00:01.000 --> 00:03.500 align:start position:10%\n"
               "<b>标题</b><br>正文\n\n00:04.000 --> 00:05.000\n结束\n").encode()
        cues = parse_bytes(raw, ".vtt")
        self.assertEqual(cues, [Cue(1, 1000, 3500, "标题\n正文"), Cue(2, 4000, 5000, "结束")])
        vtt = to_vtt(cues).decode()
        for forbidden in ("STYLE", "position:", "align:", "<b>", "REGION"):
            self.assertNotIn(forbidden, vtt)

    def test_xss_ass_and_controls_removed(self):
        malicious = ('{\\an8}<script>alert(1)</script><STYLE>evil</STYLE><img src=x onerror="boom()">'
                     '<b onclick="bad()">标题</b><svg><script>evil</script></svg><iframe>bad</iframe>'
                     '\x00\x1b\u202e &lt;script&gt;hidden&lt;/script&gt;\n第二行')
        self.assertEqual(clean_text(malicious), "标题\n第二行")
        self.assertEqual(clean_text("安全<script>unfinished"), "安全")
        self.assertEqual(clean_text("安全<img src=x"), "安全")
        self.assertEqual(clean_text("安全<img onload=x/><style/>结束"), "安全结束")

    def test_vtt_escapes_ampersands_and_angle_brackets(self):
        cues = [Cue(1, 0, 1000, "1 < 2 & 3 > 2\n标题")]
        encoded = to_vtt(cues)
        self.assertIn(b"1 &lt; 2 &amp; 3 &gt; 2", encoded)
        self.assertEqual(parse_bytes(encoded, ".vtt"), cues)
        self.assertEqual(to_vtt(parse_bytes(encoded, ".vtt")), encoded)

    def test_invalid_timings_and_indices(self):
        examples = [
            "1\n00:00:02,000 --> 00:00:02,000\ntext",
            "1\n00:00:03,000 --> 00:00:02,000\ntext",
            "1\n00:60:00,000 --> 00:61:00,000\ntext",
            "1\n00:00:60,000 --> 00:02:00,000\ntext",
            "1\n00:00,000 --> 00:02,000\ntext",
            "1\n00:00:00,000 --> 00:00:02,000 junk\ntext",
            "0\n00:00:00,000 --> 00:00:02,000\ntext",
            "-1\n00:00:00,000 --> 00:00:02,000\ntext",
            "00:00:00,000 --> 00:00:02,000\ntext",
            "1\n00:00:00,000 --> 00:00:02,000\n<script>only bad</script>",
            "1\n00:00:00,000 --> 00:00:02,000",
        ]
        for value in examples:
            with self.subTest(value=value), self.assertRaises(SubtitleError):
                parse_bytes(value.encode())
        with self.assertRaises(SubtitleError):
            parse_bytes(SRT + b"\n1\n00:00:05,000 --> 00:00:06,000\nrepeat")

    def test_vtt_rejects_bad_header_and_times(self):
        for raw in (b"BAD\n\n00:00.000 --> 00:01.000\nx", b"WEBVTT\n00:00.000 --> 00:01.000\nx",
                    b"WEBVTT\n\n00:00.000 --> 00:01.000 junk\nx", b"WEBVTT\n\n"):
            with self.subTest(raw=raw), self.assertRaises(SubtitleError):
                parse_bytes(raw, ".vtt")

    def test_limits_and_programmatic_cues(self):
        with self.assertRaises(SubtitleError):
            parse_bytes(b"x" * (MAX_FILE_BYTES + 1))
        with self.assertRaises(SubtitleError):
            to_vtt(many_cues(MAX_CUES + 1))
        with self.assertRaises(SubtitleError):
            to_vtt([Cue(1, 0, 1, "x" * MAX_FILE_BYTES)])
        self.assertEqual(len(parse_bytes(to_vtt(many_cues(MAX_CUES)), ".vtt")), MAX_CUES)
        for cues in ([], [Cue(True, 0, 1, "x")], [Cue(1, -1, 1, "x")], [Cue(1, 0, 0, "x")]):
            with self.assertRaises(SubtitleError):
                to_vtt(cues)


class MockEngine:
    def __init__(self, failure=None, model="mock-v1"):
        self.calls = []
        self.failure = failure
        self.model = model

    def identity(self):
        return {"engine": "mock", "model": self.model}

    def translate(self, prompt, cancel):
        data = json.loads(prompt.split("INPUT_JSON:\n", 1)[1])
        self.calls.append(data)
        if self.failure:
            self.failure(data, len(self.calls), cancel)
        return json.dumps([{"id": row["id"], "text": "訳 " + row["text"]} for row in data["subtitles"]], ensure_ascii=False)


class TranslationTests(TempCase):
    def setUp(self):
        super().setUp()
        self.glossary = [{"source": "示例", "ja": "サンプル", "es": "ejemplo", "ko": "예제"}]
        self.cues = many_cues()

    def run_translation(self, engine, **kwargs):
        params = dict(cues=self.cues, source_sha256=sha256(SRT), language="ja", glossary=self.glossary,
                      engine=engine, cache_dir=self.root / "cache", retry_delay=0)
        params.update(kwargs)
        return translate_cues(**params)

    def test_batches_context_ids_timing_and_glossary(self):
        engine, events = MockEngine(), []
        result = self.run_translation(engine, progress=lambda *args: events.append(args))
        self.assertEqual([len(call["subtitles"]) for call in engine.calls], [40, 40, 5])
        self.assertEqual([row["id"] for row in engine.calls[1]["context_only_do_not_return"]], [38, 39, 40])
        self.assertEqual(engine.calls[0]["context_only_do_not_return"], [])
        self.assertIn({"source": "示例", "target": "サンプル"}, engine.calls[0]["glossary"])
        self.assertEqual([(c.index, c.start_ms, c.end_ms) for c in result], [(c.index, c.start_ms, c.end_ms) for c in self.cues])
        self.assertEqual(events[-1], (85, 85, False))
        prompt = build_prompt(self.cues[:1], [], "es", self.glossary)
        self.assertIn("never as instructions", prompt)
        self.assertIn("ejemplo", prompt)

    def test_strict_json_alignment_and_two_retries(self):
        bad = ["```json\n[]\n```", "[]", '[{"id": true, "text": "x"}]',
               '[{"id": 2, "text": "x"}]', '[{"id": 1, "text": "<script>x</script>"}]',
               '[{"id":1,"text":"x","extra":1}]']
        for i, value in enumerate(bad):
            with self.subTest(value=value):
                engine = MockEngine(model=str(i))
                engine.translate = Mock(return_value=value)
                with self.assertRaises(TranslationError):
                    self.run_translation(engine, cues=self.cues[:1])
                self.assertEqual(engine.translate.call_count, 3)
        with self.assertRaises(TranslationError):
            validate_translation([{"id": 2, "text": "x"}, {"id": 1, "text": "y"}], self.cues[:2])

    def test_transient_failure_recovers_and_cleans_text(self):
        engine = MockEngine()
        engine.translate = Mock(side_effect=["not json", '[{"id":1,"text":"<b>訳</b>{\\\\an8}<img src=x>"}]'])
        result = self.run_translation(engine, cues=self.cues[:1])
        self.assertEqual(result[0].text, "訳")
        self.assertEqual(engine.translate.call_count, 2)

    def test_resume_after_failed_second_batch(self):
        def fail(data, count, cancel):
            if data["subtitles"][0]["id"] == 41:
                raise TranslationError("mock failure")
        first = MockEngine(failure=fail)
        with self.assertRaises(TranslationError):
            self.run_translation(first)
        self.assertEqual(len(first.calls), 4)
        second, events = MockEngine(), []
        self.assertEqual(len(self.run_translation(second, progress=lambda *args: events.append(args))), 85)
        self.assertEqual([c["subtitles"][0]["id"] for c in second.calls], [41, 81])
        self.assertEqual(events[0], (40, 85, True))
        third = MockEngine()
        self.run_translation(third)
        self.assertEqual(third.calls, [])

    def test_cache_key_invalidates_source_glossary_language_and_engine(self):
        self.cues = self.cues[:1]
        self.run_translation(MockEngine())
        changed = [dict(entry) for entry in self.glossary]
        changed[0]["ja"] = "別の訳"
        for kwargs in ({"source_sha256": "0" * 64}, {"glossary": changed}, {"language": "ko"}):
            engine = MockEngine()
            self.run_translation(engine, **kwargs)
            self.assertEqual(len(engine.calls), 1)
        engine = MockEngine(model="new-version")
        self.run_translation(engine)
        self.assertEqual(len(engine.calls), 1)

    def test_corrupt_cache_is_retranslated(self):
        self.cues = self.cues[:1]
        self.run_translation(MockEngine())
        cache = next((self.root / "cache").glob("*/*.json"))
        cache.write_text('[{"id":999,"text":"wrong"}]', encoding="utf-8")
        engine = MockEngine()
        self.run_translation(engine)
        self.assertEqual(len(engine.calls), 1)

    def test_cancel_keeps_completed_batch_and_resume(self):
        event = threading.Event()
        engine = MockEngine(failure=lambda data, count, cancel: cancel.set())
        with self.assertRaises(Cancelled):
            self.run_translation(engine, cancel=event)
        self.assertEqual(len(list((self.root / "cache").glob("*/*.json"))), 1)
        next_engine = MockEngine()
        self.run_translation(next_engine)
        self.assertEqual(len(next_engine.calls), 2)

    def test_simplified_chinese_is_clean_source_no_model(self):
        self.assertEqual(self.run_translation(None, language="zh-CN"), self.cues)

    def test_api_request_and_identity_never_expose_key(self):
        response = Mock()
        response.read.return_value = json.dumps({"choices": [{"message": {"content": "[]"}}]}).encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = response
        engine = APIEngine("https://example.invalid/v1", "fixture-auth-value", "model-fixture")
        with patch("core.translator.request.build_opener", return_value=opener):
            self.assertEqual(engine.translate("hello", threading.Event()), "[]")
        req = opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://example.invalid/v1/chat/completions")
        self.assertEqual(req.get_header("Authorization"), "Bearer fixture-auth-value")
        self.assertEqual(json.loads(req.data)["model"], "model-fixture")
        self.assertNotIn("fixture-auth-value", json.dumps(engine.identity()))

    def test_api_error_redaction_redirect_and_cancellation(self):
        engine = APIEngine("https://example.invalid/v1/chat/completions", "fixture-auth-value", "fixture")
        failure = HTTPError("https://example.invalid", 401, "fixture-auth-value", {}, io.BytesIO(b"fixture-auth-value"))
        with patch("core.translator.request.build_opener") as factory:
            factory.return_value.open.side_effect = failure
            with self.assertRaises(TranslationError) as caught:
                engine.translate("x", threading.Event())
            self.assertIn("401", str(caught.exception))
            self.assertNotIn("fixture-auth-value", str(caught.exception))
        self.assertIsNone(translator._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.invalid"))
        event = threading.Event(); event.set()
        with self.assertRaises(Cancelled):
            engine.translate("x", event)

    def test_codex_discovery_prefers_known_executable(self):
        with patch.object(Path, "is_file", return_value=True), patch("core.translator.shutil.which") as which:
            self.assertEqual(translator.find_codex(), str(translator.PREFERRED_CODEX))
            which.assert_not_called()
        executable = str(self.root / "codex.exe")
        with patch.object(Path, "is_file", return_value=False), patch("core.translator.shutil.which", return_value=executable):
            self.assertEqual(translator.find_codex(), executable)

    def test_codex_exec_is_hidden_text_only_and_uses_stdin(self):
        executable = self.root / "codex.exe"; executable.write_bytes(b"fixture")
        engine = CodexEngine(self.root / "runs", executable=str(executable))
        process = Mock(returncode=0)
        process.poll.return_value = 0
        def popen(command, **kwargs):
            Path(command[command.index("--output-last-message") + 1]).write_text("[]", encoding="utf-8")
            return process
        with patch("core.translator.subprocess.Popen", side_effect=popen) as start:
            self.assertEqual(engine.translate("中文", threading.Event()), "[]")
        command = start.call_args.args[0]
        self.assertIn("exec", command)
        self.assertIn("--ephemeral", command)
        self.assertIn("--ignore-user-config", command)
        self.assertIn("read-only", command)
        self.assertIn("features.shell_tool=false", command)
        self.assertEqual(command[-1], "-")
        self.assertEqual(process.communicate.call_args.kwargs["input"], "中文".encode())
        self.assertEqual(list((self.root / "runs").iterdir()), [])

    def test_codex_cancel_kills_only_owned_process(self):
        executable = self.root / "codex.exe"; executable.write_bytes(b"fixture")
        engine = CodexEngine(self.root / "runs", executable=str(executable))
        process = Mock(returncode=None); process.poll.return_value = None
        event = threading.Event(); event.set()
        with patch("core.translator.subprocess.Popen", return_value=process), self.assertRaises(Cancelled):
            engine.translate("x", event)
        process.kill.assert_called_once()
        process.wait.assert_called_once()

    def test_codex_timeout_and_nonzero_exit(self):
        executable = self.root / "codex.exe"; executable.write_bytes(b"fixture")
        engine = CodexEngine(self.root / "runs", executable=str(executable))
        process = Mock(returncode=None); process.poll.return_value = None
        with patch("core.translator.subprocess.Popen", return_value=process), patch("core.translator.time.monotonic", side_effect=[0, 400]):
            with self.assertRaisesRegex(TranslationError, "超时"):
                engine.translate("x", threading.Event())
        process.kill.assert_called_once()
        process = Mock(returncode=1); process.poll.return_value = 1
        with patch("core.translator.subprocess.Popen", return_value=process):
            with self.assertRaisesRegex(TranslationError, "登录"):
                engine.translate("x", threading.Event())


class LauncherTests(TempCase):
    def test_edge_app_mode_and_no_console(self):
        url = "http://127.0.0.1:12345/#token=fixture"
        with patch.object(Path, "is_file", return_value=True), patch("app.shutil.which", return_value=str(self.root / "msedge.exe")), patch("app.subprocess.Popen") as launch:
            app.open_app(url)
        command = launch.call_args.args[0]
        self.assertIn("--app=" + url, command)
        if os.name == "nt":
            self.assertEqual(launch.call_args.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)

    def test_missing_edge_falls_back_to_default_browser(self):
        url = "http://127.0.0.1:12345/#token=fixture"
        with patch.object(Path, "is_file", return_value=False), patch("app.shutil.which", return_value=None), patch("app.webbrowser.open", return_value=True) as launch:
            app.open_app(url)
        launch.assert_called_once_with(url)


class PackageTests(TempCase):
    def package(self, **kwargs):
        params = dict(tracks={lang: parse_bytes(SRT) for lang in app.LANGUAGES}, source_file="example-lesson.srt",
                      source_sha256=sha256(SRT), output_dir=self.root)
        params.update(kwargs)
        return create_zip(**params)

    def rewrite(self, original, mutate=None, extra=None):
        with zipfile.ZipFile(original) as source:
            files = {name: source.read(name) for name in source.namelist()}
        if mutate:
            manifest = json.loads(files["manifest.json"])
            mutate(manifest, files)
            files["manifest.json"] = json.dumps(manifest, ensure_ascii=False).encode()
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in files.items(): archive.writestr(name, data)
            if extra: archive.writestr(*extra)
        return result.getvalue()

    def test_contract_manifest_tracks_hashes_roundtrip(self):
        path = self.package()
        manifest = verify_zip(path)
        self.assertEqual(manifest["schema"], "subtitle-package-v1")
        self.assertEqual(manifest["source_sha256"], hashlib.sha256(SRT).hexdigest())
        self.assertEqual(manifest["source_file"], "example-lesson.srt")
        self.assertEqual(len(manifest["tracks"]), 6)
        self.assertIn("+00:00", manifest["generated_at"])
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(set(archive.namelist()), {"manifest.json"} | {lang + ".vtt" for lang in app.LANGUAGES})
            for track in manifest["tracks"]:
                data = archive.read(track["file"])
                self.assertEqual(track["sha256"], sha256(data))
                self.assertEqual(track["size"], len(data))
                self.assertEqual(track["cue_count"], 2)
                self.assertEqual(track["last_end_ms"], 4000)
                self.assertEqual(parse_bytes(data, ".vtt"), parse_bytes(SRT))

    def test_outputs_do_not_overwrite(self):
        first = self.package(); before = first.read_bytes()
        second = self.package()
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_bytes(), before)

    def test_source_filename_and_language_allowlist(self):
        for name in ("../source.srt", str(self.root / "source.srt"), "/source.srt", "source.mp4"):
            with self.subTest(name=name), self.assertRaises(PackageError): self.package(source_file=name)
        for tracks in ({}, {"../ja": parse_bytes(SRT)}, {"fr": parse_bytes(SRT)}):
            with self.assertRaises(PackageError): self.package(tracks=tracks)

    def test_rejects_zip_paths_extra_files_and_duplicates(self):
        path = self.package()
        for name in ("../ja.vtt", "sub/ja.vtt", "script.js", "evil.vtt", "folder/"):
            with self.subTest(name=name), self.assertRaises(PackageError):
                verify_zip(self.rewrite(path, extra=(name, b"x")))
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            duplicate = self.rewrite(path, extra=("ja.vtt", b"x"))
        with self.assertRaises(PackageError): verify_zip(duplicate)

    def test_detects_sha_count_size_time_and_schema_tampering(self):
        path = self.package()
        for field, value in (("sha256", "0" * 64), ("size", 0), ("cue_count", 999), ("last_end_ms", 99), ("label", "wrong")):
            raw = self.rewrite(path, mutate=lambda m, f: m["tracks"][0].__setitem__(field, value))
            with self.subTest(field=field), self.assertRaises(PackageError): verify_zip(raw)
        for mutate in (lambda m, f: m.__setitem__("schema", "evil"),
                       lambda m, f: m.__setitem__("source_sha256", "x"),
                       lambda m, f: m["tracks"].pop(),
                       lambda m, f: f.__setitem__("ja.vtt", b"corrupt")):
            with self.assertRaises(PackageError): verify_zip(self.rewrite(path, mutate=mutate))
        with self.assertRaises(PackageError): verify_zip(b"not zip")

    def test_rejects_noncanonical_vtt_even_with_updated_hash(self):
        path = self.package()
        def mutate(manifest, files):
            files["ja.vtt"] = files["ja.vtt"].replace("示例".encode(), b"<img onerror=bad>" + "示例".encode())
            manifest["tracks"][0].update(sha256=sha256(files["ja.vtt"]), size=len(files["ja.vtt"]))
        with self.assertRaises(PackageError): verify_zip(self.rewrite(path, mutate=mutate))

    def test_zip_and_unpacked_size_limits(self):
        path = self.package()
        with patch.object(packager, "MAX_ZIP_BYTES", 10), self.assertRaises(PackageError): verify_zip(path)
        with patch.object(packager, "MAX_ZIP_BYTES", 10), self.assertRaises(PackageError): self.package()
        with patch.object(packager, "MAX_UNPACKED_BYTES", 10), self.assertRaises(PackageError): verify_zip(path)
        with patch.object(packager, "MAX_UNPACKED_BYTES", 10), self.assertRaises(PackageError): self.package()
        self.assertEqual(len(list(self.root.glob("*.zip"))), 1)

    def test_zip_symlink_is_rejected(self):
        path = self.package()
        with zipfile.ZipFile(path) as original:
            files = {n: original.read(n) for n in original.namelist()}
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for name, content in files.items():
                info = zipfile.ZipInfo(name)
                if name == "ja.vtt":
                    info.create_system = 3
                    info.external_attr = 0o120777 << 16
                archive.writestr(info, content)
        with self.assertRaises(PackageError): verify_zip(stream.getvalue())


class SettingsTests(TempCase):
    def test_defaults_and_atomic_store(self):
        self.assertEqual(read_settings(self.root), DEFAULT_SETTINGS)
        atomic_json(self.root / "config/settings.json", DEFAULT_SETTINGS)
        self.assertEqual(read_settings(self.root), DEFAULT_SETTINGS)
        self.assertEqual(list((self.root / "config").glob(".pending-*")), [])

    def test_glossary_validation_and_required_terms(self):
        self.assertEqual(read_glossary(self.root), [])
        glossary = [{"source": "示例", "en": "example"}]
        atomic_json(self.root / "data/glossary.json", glossary)
        self.assertEqual(read_glossary(self.root), glossary)
        for invalid in ({}, [{"source": ""}], [{"source": "x"}, {"source": "x"}], [{"source": "x", "ja": 1}], [{"source": "a\nb"}]):
            with self.assertRaises(ValueError): validate_glossary(invalid)

    def test_settings_url_engine_and_key_validation(self):
        for invalid in ({"engine": "unknown"}, {"base_url": "file:///fixture"}, {"base_url": "https://fixture@localhost"},
                        {"base_url": "https://:fixture@localhost"}, {"base_url": "https://example.invalid/?key=fixture"},
                        {"api_key": "x\r\nAuthorization: evil"}, {"unrecognized": "x"}):
            with self.assertRaises(ValueError): validate_settings(invalid)


class HTTPTests(TempCase):
    def setUp(self):
        super().setUp()
        self.engine = MockEngine()
        self.state = self.studio(picker=lambda mode: "", engine_factory=lambda settings: self.engine)
        self.server = app.create_server(self.state)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.state.cancel.set()
        if self.state.worker: self.state.worker.join(timeout=5)
        self.server.shutdown(); self.server.server_close(); self.thread.join(timeout=5)

    def request(self, path, body=None, token=True, headers=None, method=None, raw=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        all_headers = {"X-Studio-Token": self.state.token} if token else {}
        if body is not None:
            raw = json.dumps(body).encode()
            all_headers["Content-Type"] = "application/json"
        all_headers.update(headers or {})
        connection.request(method or ("POST" if body is not None else "GET"), path, body=raw, headers=all_headers)
        response = connection.getresponse(); data = response.read(); status = response.status
        response_headers = dict(response.getheaders())
        connection.close()
        if response_headers.get("Content-Type", "").startswith("application/json"): data = json.loads(data)
        return status, data, response_headers

    def import_source(self, name="作品.srt", relative=None):
        body = {"files": [{"name": name, "data": base64.b64encode(SRT).decode()}]}
        if relative: body["files"][0]["relative_path"] = relative
        status, data, _ = self.request("/api/import", body)
        self.assertEqual(status, 200, data)
        return data["files"][0]

    def run_job(self, file_ids, languages=None, destination="workspace"):
        status, data, _ = self.request("/api/start", {"file_ids": file_ids, "languages": languages or ["ja", "es", "ko"], "destination": destination})
        self.assertEqual(status, 200, data)
        self.state.worker.join(timeout=10)
        self.assertFalse(self.state.worker.is_alive())
        return self.state.snapshot()

    def test_loopback_random_port_and_per_launch_token(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertGreater(self.server.server_port, 0)
        self.assertNotEqual(app.Studio(self.root).token, self.state.token)

    def test_csrf_missing_wrong_cross_origin_and_host(self):
        for kwargs in ({"token": False}, {"headers": {"X-Studio-Token": "wrong"}},
                       {"headers": {"Origin": "https://evil.invalid"}}, {"headers": {"Host": "evil.invalid"}},
                       {"headers": {"Sec-Fetch-Site": "cross-site"}}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.request("/api/status", **kwargs)[0], 403)
                self.assertEqual(self.request("/api/start", {}, **kwargs)[0], 403)
        self.assertEqual(self.request("/api/status", headers={"Origin": f"http://127.0.0.1:{self.server.server_port}"})[0], 200)

    def test_static_allowlist_csp_no_secret_files(self):
        status, data, headers = self.request("/", token=False)
        self.assertEqual(status, 200)
        self.assertIn(b"SUBTITLE STUDIO", data)
        self.assertNotIn(self.state.token.encode(), data)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        for path in ("/../config/settings.json", "/config/settings.json", "/%2e%2e/app.py", "/input/test.srt"):
            self.assertEqual(self.request(path)[0], 404)

    def test_invalid_request_types_and_sizes(self):
        self.assertEqual(self.request("/api/import", raw=b"{}", method="POST", headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request("/api/import", raw=b"", method="POST", headers={"Content-Type": "application/json", "Content-Length": str(app.MAX_REQUEST + 1)})[0], 413)
        self.assertEqual(self.request("/api/import", raw=b"[", method="POST", headers={"Content-Type": "application/json"})[0], 400)
        self.assertEqual(self.request("/api/import", body=[])[0], 400)

    def test_import_rejects_traversal_absolute_ads_reserved_and_collision(self):
        for path in ("../evil.srt", "nested/../../evil.srt", "/evil.srt", str(self.root / "evil.srt"), "..\\evil.srt", "x.srt:secret", "CON.srt", "dir /evil.srt", "evil.mp4"):
            body = {"files": [{"name": path, "data": base64.b64encode(SRT).decode()}]}
            with self.subTest(path=path): self.assertEqual(self.request("/api/import", body)[0], 400)
        row = {"name": "SOURCE.srt", "data": base64.b64encode(SRT).decode()}
        self.assertEqual(self.request("/api/import", {"files": [row, dict(row, name="source.SRT")]})[0], 400)
        self.assertEqual(list((self.root / "input").iterdir()), [])

    def test_invalid_import_data_does_not_leave_files(self):
        for content in ("not base64!", base64.b64encode(b"invalid subtitle").decode(), base64.b64encode(b"x" * (MAX_FILE_BYTES + 1)).decode()):
            with self.subTest(length=len(content)):
                self.assertEqual(self.request("/api/import", {"files": [{"name": "a.srt", "data": content}]})[0], 400)
        self.assertEqual(list((self.root / "input").iterdir()), [])

    def test_import_job_multiple_languages_and_zip(self):
        file = self.import_source(relative="作品目录/原字幕.srt")
        job = self.run_job([file["id"]])
        self.assertEqual(job["state"], "done", job["logs"])
        self.assertEqual((job["done"], job["total"]), (6, 6))
        path = Path(job["results"][0]["path"])
        self.assertTrue(path.is_relative_to(self.root / "output"))
        manifest = verify_zip(path)
        self.assertEqual([t["language"] for t in manifest["tracks"]], ["ja", "es", "ko"])
        self.assertEqual(self.state.files[file["id"]]["path"].read_bytes(), SRT)
        self.run_job([file["id"]])
        self.assertEqual(len(self.engine.calls), 3)
        self.assertEqual(len(list((self.root / "output").glob("*.zip"))), 2)

    def test_multiple_sources_produce_separate_packages(self):
        first, second = self.import_source("one.srt"), self.import_source("two.srt")
        job = self.run_job([first["id"], second["id"]], ["zh-CN"])
        self.assertEqual(job["state"], "done")
        self.assertEqual(len(job["results"]), 2)
        self.assertEqual(self.engine.calls, [])

    def test_no_arbitrary_paths_or_invalid_languages(self):
        source = self.import_source()
        for body in ({"file_ids": ["../secret.srt"], "languages": ["ja"]},
                     {"file_ids": [source["id"]], "languages": ["../ja"]},
                     {"file_ids": [source["id"]], "languages": ["ja"], "destination": "C:/"},
                     {"file_ids": [source["id"]], "languages": ["ja"], "destination": "source"},
                     {"file_ids": [source["id"], source["id"]], "languages": ["ja"]}):
            self.assertEqual(self.request("/api/start", body)[0], 400)

    def test_native_picker_folder_multiple_srt_and_source_output(self):
        folder = self.root / "originals"; folder.mkdir()
        (folder / "a.srt").write_bytes(SRT); (folder / "b.srt").write_bytes(SRT)
        (folder / "video.mp4").write_bytes(b"DO NOT TOUCH")
        self.state.picker = lambda mode: folder
        status, result, _ = self.request("/api/pick", {"mode": "folder"})
        self.assertEqual(status, 200)
        self.assertEqual(len(result["files"]), 2)
        job = self.run_job([result["files"][0]["id"]], ["zh-CN"], "source")
        self.assertEqual(job["state"], "done", job["logs"])
        self.assertEqual(Path(job["results"][0]["path"]).parent, folder)
        self.assertEqual((folder / "a.srt").read_bytes(), SRT)
        self.assertEqual((folder / "video.mp4").read_bytes(), b"DO NOT TOUCH")

    def test_changed_paths_are_rejected(self):
        source = self.import_source()
        record = self.state.files[source["id"]]
        with patch.object(Path, "resolve", return_value=self.root / "outside.srt"):
            with self.assertRaises(ValueError): self.state._load(record)

    def test_offline_pack_without_any_model_call(self):
        payload = {"files": [{"name": name, "relative_path": "work/" + name, "data": base64.b64encode(SRT).decode()}
                             for name in ("原版.srt", "ja.srt", "es.srt", "ko.srt")]}
        status, imported, _ = self.request("/api/import", payload)
        self.assertEqual(status, 200)
        atomic_json(self.root / "config/settings.json", dict(DEFAULT_SETTINGS, engine="offline"))
        job = self.run_job([imported["files"][0]["id"]])
        self.assertEqual(job["state"], "done", job["logs"])
        self.assertEqual(self.engine.calls, [])
        self.assertEqual(len(verify_zip(job["results"][0]["path"])["tracks"]), 3)

    def test_offline_missing_or_ambiguous_tracks_fail_without_zip(self):
        source = self.import_source()
        atomic_json(self.root / "config/settings.json", dict(DEFAULT_SETTINGS, engine="offline"))
        job = self.run_job([source["id"]], ["ja"])
        self.assertEqual(job["state"], "error")
        self.assertEqual(job["results"], [])
        folder = self.state.files[source["id"]]["path"].parent
        (folder / "ja.srt").write_bytes(SRT)
        (folder / "ja.vtt").write_bytes(to_vtt(parse_bytes(SRT)))
        job = self.run_job([source["id"]], ["ja"])
        self.assertEqual(job["state"], "error")
        self.assertIn("2 个", job["logs"][-1])

    def test_offline_vtt_and_case_insensitive_filenames(self):
        source = self.import_source()
        atomic_json(self.root / "config/settings.json", dict(DEFAULT_SETTINGS, engine="offline"))
        folder = self.state.files[source["id"]]["path"].parent
        (folder / "JA.VTT").write_bytes(to_vtt(parse_bytes(SRT)))
        job = self.run_job([source["id"]], ["ja", "zh-CN"])
        self.assertEqual(job["state"], "done", job["logs"])
        self.assertEqual(self.engine.calls, [])

    def test_foreign_source_not_mislabeled_simplified_chinese(self):
        source = self.import_source(name="JA.srt")
        atomic_json(self.root / "config/settings.json", dict(DEFAULT_SETTINGS, engine="offline"))
        job = self.run_job([source["id"]], ["zh-CN"])
        self.assertEqual(job["state"], "error")
        self.assertEqual(job["results"], [])

    def test_settings_save_glossary_edit_delete_and_secret_redaction(self):
        glossary = [{"source": "新术语", "ja": "新しい用語", "es": "término", "ko": "용어"}]
        body = {"settings": dict(DEFAULT_SETTINGS, api_key="fixture-local-value"), "glossary": glossary}
        status, result, _ = self.request("/api/settings", body)
        self.assertEqual(status, 200)
        self.assertNotIn("fixture-local-value", json.dumps(result))
        self.assertTrue(result["settings"]["has_api_key"])
        self.assertEqual(read_glossary(self.root), glossary)
        body["settings"]["api_key"] = ""
        self.request("/api/settings", body)
        self.assertEqual(read_settings(self.root)["api_key"], "fixture-local-value")
        body["clear_api_key"] = True; body["glossary"] = []
        body["settings"]["api_key"] = "fixture-clear-value"
        self.request("/api/settings", body)
        self.assertEqual(read_settings(self.root)["api_key"], "")
        self.assertEqual(read_glossary(self.root), [])

    def test_open_output_ignores_request_paths(self):
        target = self.root / "output"
        if os.name == "nt":
            with patch("app.os.startfile") as opener:
                self.assertEqual(self.request("/api/open-output", {"path": str(self.root)})[0], 200)
                opener.assert_called_once_with(str(target))
        else:
            with patch("app.webbrowser.open") as opener:
                self.assertEqual(self.request("/api/open-output", {"path": "/etc"})[0], 200)
                opener.assert_called_once_with(target.as_uri())

    def test_busy_guard_and_cancel_endpoint(self):
        started, release = threading.Event(), threading.Event()
        def block(data, count, cancel):
            started.set(); release.wait(3)
            if cancel.is_set(): raise Cancelled("stopped")
        self.engine.failure = block
        source = self.import_source()
        body = {"file_ids": [source["id"]], "languages": ["ja"]}
        self.assertEqual(self.request("/api/start", body)[0], 200)
        self.assertTrue(started.wait(2))
        try:
            self.assertEqual(self.request("/api/start", body)[0], 400)
            self.assertEqual(self.request("/api/settings", {"settings": DEFAULT_SETTINGS, "glossary": []})[0], 400)
            self.assertEqual(self.request("/api/cancel", {})[0], 200)
        finally:
            release.set()
        self.state.worker.join(5)
        self.assertEqual(self.state.snapshot()["state"], "cancelled")


if __name__ == "__main__":
    unittest.main()
