"""Small validated settings/glossary store; never log credentials."""

import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

LANGUAGES = {"ja": "日本語", "es": "Español", "ko": "한국어", "en": "English", "zh-TW": "繁體中文", "zh-CN": "简体中文"}
DEFAULT_SETTINGS = {"engine": "codex", "base_url": "https://api.openai.com/v1", "api_key": "", "model": ""}


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def validate_settings(value):
    if not isinstance(value, dict) or set(value) - set(DEFAULT_SETTINGS):
        raise ValueError("设置字段无效。")
    result = dict(DEFAULT_SETTINGS, **value)
    if any(not isinstance(v, str) or len(v) > 4096 for v in result.values()):
        raise ValueError("设置值必须为文本，且不能过长。")
    if result["engine"] not in {"codex", "api", "offline"}:
        raise ValueError("翻译引擎无效。")
    url = urlsplit(result["base_url"])
    if url.scheme not in {"https", "http"} or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("Base URL 必须为 http(s) 地址，不能含账号、参数或片段。")
    if any(c in result["api_key"] for c in "\r\n"):
        raise ValueError("API Key 不能包含换行。")
    result["base_url"] = result["base_url"].rstrip("/")
    result["model"] = result["model"].strip()
    return result


def validate_glossary(value):
    if not isinstance(value, list) or len(value) > 500:
        raise ValueError("术语表必须为列表，最多 500 项。")
    result, seen = [], set()
    for entry in value:
        if not isinstance(entry, dict) or set(entry) - ({"source"} | set(LANGUAGES)):
            raise ValueError("术语字段无效。")
        if any(not isinstance(v, str) or len(v) > 200 for v in entry.values()):
            raise ValueError("每个术语必须为不超过 200 字的文本。")
        entry = {key: value.strip() for key, value in entry.items()}
        source = entry.get("source", "")
        if not source or source in seen:
            raise ValueError("中文术语不能为空或重复。")
        if any("\n" in v or "\r" in v for v in entry.values()):
            raise ValueError("术语不能包含换行。")
        seen.add(source)
        result.append(entry)
    return result


def read_settings(root):
    path = Path(root) / "config" / "settings.json"
    if not path.exists():
        return dict(DEFAULT_SETTINGS)
    return validate_settings(json.loads(path.read_text(encoding="utf-8")))


def read_glossary(root):
    path = Path(root) / "data" / "glossary.json"
    if not path.exists():
        return []
    return validate_glossary(json.loads(path.read_text(encoding="utf-8")))
