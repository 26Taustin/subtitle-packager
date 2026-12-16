"""Strict subtitle parsing and plain-text WebVTT serialization."""

from dataclasses import dataclass
from html import escape, unescape
from html.parser import HTMLParser
from pathlib import Path
import re
import unicodedata

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_CUES = 10_000
TIME = r"(?:\d{2,}:)?\d{2}:\d{2}[.,]\d{3}"
TIMING = re.compile(rf"^({TIME})\s+-->\s+({TIME})(.*)$")
SETTINGS = re.compile(r"(?:\s+(?:align|line|position|size|vertical):\S+)*\s*$")


class SubtitleError(ValueError):
    pass


@dataclass(frozen=True)
class Cue:
    index: int
    start_ms: int
    end_ms: int
    text: str


def normalize(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in {"Cc", "Cf", "Cs"})


class _PlainText(HTMLParser):
    BLOCKED = {"script", "style", "iframe", "object", "svg", "math", "template", "noscript"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocked = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCKED:
            self.blocked.append(tag)
        elif not self.blocked and tag == "br":
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag == "br" and not self.blocked:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.blocked:
            # Also suppress malformed nested active content up to its closing tag.
            self.blocked = self.blocked[:self.blocked.index(tag)]

    def handle_data(self, data):
        if not self.blocked:
            self.parts.append(data)


def clean_text(text):
    text = normalize(text)
    for _ in range(3):
        decoded = unescape(text)
        if decoded == text:
            break
        text = decoded
    text = re.sub(r"\{[^{}]*\}", "", text)
    parser = _PlainText()
    parser.feed(text)
    parser.close()
    plain = normalize("".join(parser.parts))
    # Incomplete HTML tags must not survive as visible markup either.
    plain = re.sub(r"</?[A-Za-z][^>]*$", "", plain)
    return "\n".join(line.strip() for line in plain.replace("\t", " ").split("\n") if line.strip())


def decode_subtitle(data):
    if len(data) > MAX_FILE_BYTES:
        raise SubtitleError("单个字幕文件不能超过 2 MiB。")
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise SubtitleError("无法识别字幕编码，请另存为 UTF-8。")


def _milliseconds(value, srt=False):
    parts = value.replace(",", ".").split(":")
    if srt and len(parts) != 3:
        raise SubtitleError("SRT 时间必须包含小时、分钟和秒。")
    if len(parts) == 2:
        parts.insert(0, "0")
    hours, minutes = int(parts[0]), int(parts[1])
    seconds, millis = map(int, parts[2].split("."))
    if minutes > 59 or seconds > 59:
        raise SubtitleError("字幕时间的分钟和秒必须小于 60。")
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def validate_cues(cues):
    if not cues or len(cues) > MAX_CUES:
        raise SubtitleError("字幕条数必须在 1 到 10,000 之间。")
    seen = set()
    for cue in cues:
        if type(cue.index) is not int or cue.index < 1 or cue.index in seen:
            raise SubtitleError("字幕序号必须为不重复的正整数。")
        seen.add(cue.index)
        if type(cue.start_ms) is not int or type(cue.end_ms) is not int or not 0 <= cue.start_ms < cue.end_ms:
            raise SubtitleError(f"第 {cue.index} 条字幕起止时间无效。")
        if not isinstance(cue.text, str) or not clean_text(cue.text):
            raise SubtitleError(f"第 {cue.index} 条字幕清洗后为空。")


def parse_bytes(data, suffix=".srt"):
    suffix = suffix.lower()
    if suffix not in {".srt", ".vtt"}:
        raise SubtitleError("只支持 .srt 和 .vtt 字幕。")
    text = normalize(decode_subtitle(data)).strip()
    blocks = re.split(r"\n[ \t]*\n", text)
    if suffix == ".vtt":
        if not blocks or not re.fullmatch(r"WEBVTT(?:[ \t].*)?", blocks[0].split("\n")[0]):
            raise SubtitleError("VTT 缺少 WEBVTT 文件头。")
        if "-->" in blocks[0]:
            raise SubtitleError("WEBVTT 文件头后必须空一行。")
        blocks = blocks[1:]
    cues = []
    for block in blocks:
        lines = block.strip().split("\n")
        if not block.strip():
            continue
        if suffix == ".vtt" and (re.match(r"^NOTE(?:[ \t]|$)", lines[0]) or lines[0] in {"STYLE", "REGION"}):
            continue
        if suffix == ".srt":
            if not re.fullmatch(r"[0-9]+", lines[0]):
                raise SubtitleError("SRT 每条字幕必须以数字序号开头。")
            index = int(lines.pop(0))
        else:
            index = len(cues) + 1
            if "-->" not in lines[0]:
                lines.pop(0)  # WebVTT identifiers may be arbitrary strings.
        if len(lines) < 2:
            raise SubtitleError("字幕缺少时间轴或正文。")
        match = TIMING.fullmatch(lines.pop(0))
        if not match or not SETTINGS.fullmatch(match[3]) or (suffix == ".srt" and match[3].strip()):
            raise SubtitleError("字幕时间轴格式不正确。")
        cues.append(Cue(index, _milliseconds(match[1], suffix == ".srt"),
                        _milliseconds(match[2], suffix == ".srt"), clean_text("\n".join(lines))))
        if len(cues) > MAX_CUES:
            raise SubtitleError("字幕不能超过 10,000 条。")
    validate_cues(cues)
    return cues


def read_subtitle(path):
    path = Path(path)
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    return data, parse_bytes(data, path.suffix)


def _timestamp(ms):
    seconds, millis = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def to_vtt(cues):
    validate_cues(cues)
    blocks = ["WEBVTT"]
    for number, cue in enumerate(cues, 1):
        blocks.append(f"{number}\n{_timestamp(cue.start_ms)} --> {_timestamp(cue.end_ms)}\n"
                      + escape(clean_text(cue.text), quote=False))
    data = ("\n\n".join(blocks) + "\n").encode("utf-8")
    if len(data) > MAX_FILE_BYTES:
        raise SubtitleError("清洗后的单条语言字幕超过 2 MiB。")
    return data
