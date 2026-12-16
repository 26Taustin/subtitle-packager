"""Flat subtitle-package-v1 ZIP creation and defensive verification."""

from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import zipfile

from .settings import LANGUAGES
from .srt_vtt import MAX_FILE_BYTES, parse_bytes, to_vtt

MAX_ZIP_BYTES = 5 * 1024 * 1024
MAX_UNPACKED_BYTES = 15 * 1024 * 1024
SCHEMA = "subtitle-package-v1"


class PackageError(ValueError):
    pass


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def _source_name(name):
    if (not isinstance(name, str) or not name or name in {".", ".."}
            or any(c in name for c in '/\\:\x00') or Path(name).suffix.lower() not in {".srt", ".vtt"}):
        raise PackageError("源字幕文件名无效。")


def verify_zip(path_or_bytes):
    if isinstance(path_or_bytes, bytes):
        size, stream = len(path_or_bytes), io.BytesIO(path_or_bytes)
    else:
        size, stream = Path(path_or_bytes).stat().st_size, path_or_bytes
    if size > MAX_ZIP_BYTES:
        raise PackageError("ZIP 不能超过 5 MiB。")
    try:
        with zipfile.ZipFile(stream) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            allowed = {"manifest.json"} | {lang + ".vtt" for lang in LANGUAGES}
            if (not 2 <= len(names) <= 7 or len(names) != len(set(names))
                    or "manifest.json" not in names or set(names) - allowed):
                raise PackageError("ZIP 必须仅包含根目录 manifest.json 和标准语言 VTT。")
            if sum(info.file_size for info in infos) > MAX_UNPACKED_BYTES:
                raise PackageError("ZIP 解压后不能超过 15 MiB。")
            for info in infos:
                limit = 65536 if info.filename == "manifest.json" else MAX_FILE_BYTES
                if info.is_dir() or info.file_size > limit or info.flag_bits & 1:
                    raise PackageError("ZIP 包含超限或加密条目。")
                if info.create_system == 3 and (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise PackageError("ZIP 不能包含符号链接。")
            if archive.testzip() is not None:
                raise PackageError("ZIP CRC 校验失败。")
            manifest = json.loads(archive.read("manifest.json"))
            if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
                raise PackageError("ZIP 契约版本无效。")
            _source_name(manifest.get("source_file"))
            if not re.fullmatch(r"[a-f0-9]{64}", manifest.get("source_sha256", "")):
                raise PackageError("源文件 SHA-256 无效。")
            stamp = datetime.fromisoformat(manifest["generated_at"])
            if stamp.tzinfo is None:
                raise PackageError("生成时间必须包含时区。")
            tracks = manifest["tracks"]
            if not isinstance(tracks, list) or not tracks:
                raise PackageError("语言轨道列表无效。")
            seen = set()
            for track in tracks:
                lang = track["language"]
                if lang not in LANGUAGES or lang in seen or track["file"] != lang + ".vtt" or track["label"] != LANGUAGES[lang]:
                    raise PackageError("语言轨道声明无效。")
                seen.add(lang)
                data = archive.read(track["file"])
                cues = parse_bytes(data, ".vtt")
                if data != to_vtt(cues):
                    raise PackageError("VTT 不是标准清洗后的格式。")
                expected = {"sha256": sha256(data), "size": len(data), "cue_count": len(cues),
                            "last_end_ms": max(c.end_ms for c in cues)}
                if any(type(track.get(key)) is not type(value) or track.get(key) != value for key, value in expected.items()):
                    raise PackageError("轨道 SHA-256、大小或时间轴校验失败。")
            if set(names) != {"manifest.json"} | {lang + ".vtt" for lang in seen}:
                raise PackageError("ZIP 内容与 manifest 不一致。")
            return manifest
    except PackageError:
        raise
    except (zipfile.BadZipFile, ValueError, KeyError, TypeError, RuntimeError, NotImplementedError, UnicodeError) as exc:
        raise PackageError("ZIP 文件损坏或清单格式不正确。") from exc


def create_zip(tracks, source_file, source_sha256, output_dir):
    _source_name(source_file)
    if not re.fullmatch(r"[a-f0-9]{64}", source_sha256):
        raise PackageError("源文件 SHA-256 无效。")
    if not tracks or set(tracks) - set(LANGUAGES):
        raise PackageError("请选择支持的目标语言。")
    stamp = datetime.now(timezone.utc)
    manifest = {"schema": SCHEMA, "generated_at": stamp.isoformat(timespec="seconds"),
                "source_file": source_file, "source_sha256": source_sha256, "tracks": []}
    files = {}
    for lang, cues in tracks.items():
        data = to_vtt(cues)
        files[lang + ".vtt"] = data
        manifest["tracks"].append({"language": lang, "label": LANGUAGES[lang], "file": lang + ".vtt",
                                   "cue_count": len(cues), "last_end_ms": max(c.end_ms for c in cues),
                                   "sha256": sha256(data), "size": len(data)})
    files["manifest.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if sum(map(len, files.values())) > MAX_UNPACKED_BYTES:
        raise PackageError("ZIP 解压后不能超过 15 MiB。")
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    payload = stream.getvalue()
    verify_zip(payload)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(source_file).stem).rstrip(" .")[:80] or "subtitles"
    basename = f"{stem}-subtitles-{stamp.astimezone().strftime('%Y%m%d-%H%M%S')}"
    number = 1
    while True:
        path = output_dir / f"{basename}{'' if number == 1 else '-' + str(number)}.zip"
        try:
            with path.open("xb") as stream:
                stream.write(payload)
            break
        except FileExistsError:
            number += 1
    try:
        verify_zip(path)
    except Exception:
        path.unlink()  # Only remove this call's newly created failed artifact.
        raise
    return path
