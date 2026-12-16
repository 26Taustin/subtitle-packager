# Subtitle Packager

English | [简体中文](README.zh-CN.md)

![Workflow illustration, not a UI screenshot](docs/overview.svg)

Prepare multilingual subtitle packages without uploading a video. Import SRT/VTT, optionally translate text using your own provider or local Codex CLI, and export verified VTT files with a manifest.

## Features
- Supports Japanese, Spanish, Korean, English, Traditional Chinese and Simplified Chinese.
- Keeps cue order and timecodes; strips unsupported subtitle markup.
- Custom glossary, batch translation and resumable cache.
- Offline packaging of existing translated tracks; ZIP verification includes names, size, hashes and schema.

## Requirements and quick start
Python 3.12+ with Tkinter and a desktop browser; no pip packages. Tested on Windows with Python 3.14. Translation additionally needs your own API configuration or a working Codex CLI installation/login. Interface: Chinese.

Download and extract this repository's source, then open PowerShell in its directory.

```powershell
python app.py
```

Opens a loopback-only service with an ephemeral port and session token. Use python app.py --no-browser to print the address instead. The server stops after about three minutes of inactivity.

## User guide
1. Import a Chinese .srt/.vtt file or a folder of subtitle files; videos are not imported.
2. Choose target languages. In settings choose Codex, an API-compatible provider, or offline mode.
3. For offline packaging, put existing translations beside the source using language names such as ja.srt, en.vtt and ko.srt, with matching cue counts and timecodes.
4. Start processing, inspect status and export a new ZIP. Existing source subtitles are read-only and existing output packages are not overwritten.

## Limitations
Translation quality depends on the chosen provider; review before use. The generic package schema is subtitle-package-v1 and is not an integration with a particular website. Offline mode packages existing translations; it is not an offline translation model.

## Data and privacy
The repository starts with an empty glossary and no keys or subtitles. Online translation sends subtitle text and supplied glossary/context to the provider you select. API keys are stored locally in config/settings.json; caches and imported subtitles remain local. These runtime directories are git-ignored.

## Tests
```powershell
python -m unittest discover -s tests -v
```

Release verification: 54 tests passed using mock translation and synthetic subtitles, without calling paid translation services. Automated tests are not a claim of complete manual acceptance on every computer.

## Introduction and contributions
See the ready-to-use [bilingual project introduction](docs/INTRODUCTION.md). Use fictional reproductions when reporting issues; never attach real media, credentials, databases or private logs.

## License
Original tool code is released under the [MIT License](LICENSE). External dependencies retain their own licenses; see [third-party notices](THIRD_PARTY_NOTICES.md).
