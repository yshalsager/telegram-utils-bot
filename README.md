# Multi-Purpose Telegram Bot

[![Open Source Love](https://badges.frapsoft.com/os/v1/open-source.png?v=103)](https://github.com/ellerbrock/open-source-badges/)
[![made-with-python](https://img.shields.io/badge/Made%20with-Python-1f425f.svg)](https://www.python.org/)

[![PayPal](https://img.shields.io/badge/PayPal-Donate-00457C?style=flat&labelColor=00457C&logo=PayPal&logoColor=white&link=https://www.paypal.me/yshalsager)](https://www.paypal.me/yshalsager)
[![Patreon](https://img.shields.io/badge/Patreon-Support-F96854?style=flat&labelColor=F96854&logo=Patreon&logoColor=white&link=https://www.patreon.com/XiaomiFirmwareUpdater)](https://www.patreon.com/XiaomiFirmwareUpdater)
[![Liberapay](https://img.shields.io/badge/Liberapay-Support-F6C915?style=flat&labelColor=F6C915&logo=Liberapay&logoColor=white&link=https://liberapay.com/yshalsager)](https://liberapay.com/yshalsager)

A versatile multilingual modular Telegram bot with multiple features.

## Features

### Bot Management

- User and permission management
- Plugin system with enable/disable functionality
- Task management and cancellation
- Help command for instructions
- Bot restart and update functionality
- Broadcast messages to all users

### File Management

- Download files from URLs using aria2
- Download / upload Telegram files
- Upload files as documents or media
- Rename Telegram files
- Create and extract zip archives
- List archive contents

### Audio Processing

- Convert audio to voice messages
- Convert between audio formats
- Compress audio files
- Cut, split, and merge audio files
- Increase audio volume
- Set title and artist metadata
- Remove silence from audio

### Video Processing

- Remove audio from videos
- Display video information
- Compress videos
- Encode videos to x265 format
- Extract video thumbnails
- Scale and resize videos
- Cut, split, and merge videos
- Extract subtitles from videos
- Replace audio in videos
- Convert videos to different formats
- Create a video from audio, and photo or subtitles

### Web Interactions

- Search and retrieve Quran ayahs and Sunnah Hadiths
- Search web using DuckDuckGo
- Search Wikipedia in multiple languages
- YouTube (and all sites supported by ytdlp) interactions (download full/segment from audio/video, playlists, subtitles)

### Text, Document, and Audio Processing

- OCR (Optical Character Recognition) using Tesseract and Gemini
- PDF processing: text extraction, compression, page extraction, cropping, splitting, and merging
- Transcription (Wit/Whisper/Cohere/Arabi + Gemini)
- Custom Gemini prompt on a replied file

### Utility Functions

- Execute shell commands
- View Telegram messages as JSON
- Generate MD5 hashes of Telegram files
- Create direct download links (planned)
- Instant Preview of web articles
- Readability extraction for web pages

## Usage

- Start the bot by sending `/start` in private or adding it to a group.
- Use `/help` to get a list of available commands and their usage.
- For file conversions, simply send a file to the bot and follow the prompts.
- Use inline queries for web searches by typing `@your_bot_username` followed by your search query. You can list all
  inline command using `@your_bot_username help`.

## User plugins

You can drop your own plugins (or `git clone` them) into `state/plugins/` and they will be loaded on startup.

- Put plugin files directly in the folder: `state/plugins/my_plugin.py`
- Plugin filenames must be valid Python module names (letters/numbers/underscore), e.g. `my_plugin.py`

Plugin modules should define `ModuleBase` subclasses with `IS_MODULE = True` (same pattern as built-in plugins in
`src/modules/plugins/`).

Custom plugins can declare dependencies using PEP 723 script metadata at the top of the plugin file, then sync them:

```python
# /// script
# dependencies = [
#   "requests>=2.32.0",
# ]
# ///
```

```bash
mise run plugins-sync
```

## Setup

Before setting up the bot:

1. Create a `.env` and fill in the required information as defined in `mise.toml`:

```dotenv
   API_ID="1234567"
   API_HASH="0123456789abcdef0123456789abcdef"
   BOT_TOKEN="1234567890:abcdefghijklmnopqrstuvwxyz0123456789"
   BOT_ADMINS='123456,123456,123456'
   # Optional (AI/Gemini)
   LLM_GEMINI_KEY="..."
   # Optional (Mistral OCR)
   MISTRAL_API_KEY="..."
   # Optional (Whisper via Groq)
   GROQ_API_KEY="..."
   # Optional (Arabic transcription via Cohere)
   COHERE_API_KEY="..."
   # Optional (tafrigh wit)
   WIT_CLIENT_ACCESS_TOKENS="..."
   # Optional (Google Play APK downloads)
   # Configure your own Aurora-compatible dispenser. Anonymous Google Play auth is disabled when unset.
   # Example opt-in value: GPLAY_DISPENSER_URL="https://auroraoss.com/api/auth"
   GPLAY_DISPENSER_URL="..."
```

### Using Docker (Recommended)

1. Make sure you have Docker and Docker Compose installed.
2. Clone this repository.
3. Run the following command in the project directory:

```bash
docker compose up --build -d
```

### YouTube cookies (Firefox on the Docker host)

Use a dedicated Firefox profile with a spare Google account; yt-dlp usage can lead to account suspension.
Keep Firefox running with a YouTube tab open so its session cookies continue rotating.

On the server's graphical desktop, start Firefox and sign in:

```bash
mkdir -p "$HOME/snap/firefox/common/youtube-bot"
chmod 700 "$HOME/snap/firefox/common/youtube-bot"
firefox --no-remote --profile "$HOME/snap/firefox/common/youtube-bot" https://www.youtube.com/
```

If Snap reports `is not a snap cgroup`, launch it in a user scope instead:

```bash
systemd-run --user --scope --unit="snap.firefox.firefox-$(cat /proc/sys/kernel/random/uuid)" -- \
  firefox --no-remote --profile "$HOME/snap/firefox/common/youtube-bot" https://www.youtube.com/
```

The helper copies Firefox's WAL and database into a private staging directory to work around Firefox's exclusive lock.
It validates the copy and uses SQLite's backup API to publish an atomic snapshot every 20 seconds.
Failed refreshes leave the previous snapshot intact; the live Firefox database is never edited. Install its user service (paths assume `~/telegram-utils-bot`):

```bash
cd ~/telegram-utils-bot
mkdir -p ~/.config/systemd/user
cp scripts/youtube-cookie-snapshot.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now youtube-cookie-snapshot.service
journalctl --user -u youtube-cookie-snapshot.service -n 10 --no-pager
```

Wait for `Cookie snapshot refreshed`, then rebuild/recreate the bot:

```bash
docker compose up --build -d --no-deps telegram_utils_bot
```

Compose mounts `state/youtube-cookies` read-only into the bot. When its `cookies.sqlite` exists at bot startup,
yt-dlp reads it as a Firefox profile and does not load or overwrite the old `state/cookies.txt`.
Without a snapshot, the existing exported-cookie behavior is preserved. Restart the bot after first enabling the snapshot.
Both the live profile and snapshot contain account credentials: never share, commit, or publish them.
The snapshot service only copies cookies. After signing in and closing the graphical Firefox window,
keep the dedicated browser running headless with:

```bash
cp scripts/youtube-firefox-headless.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now youtube-firefox-headless.service
```

Stop `youtube-firefox-headless.service` before reopening the same profile graphically to renew a login.
User services require a running user session; enable lingering if they must survive logout or start at boot.
Headless Firefox can maintain the session, but Google may still require an interactive login later.

For YouTube extraction failures, upgrade yt-dlp to the latest nightly before changing clients or runtimes.
Keep the bgutil server and plugin versions matched; verify `http://127.0.0.1:4416/ping` responds on the host.
Deno is already installed in the bot image and is yt-dlp's default JS runtime.

### Without Docker

1. Install system dependencies:
    - FFmpeg
    - aria2
    - Any other system-level dependencies (refer to the Dockerfile for a complete list)
2. Install tools + Python (recommended, Python 3.13+):
    - `mise install`
3. Install Python dependencies:
    - `uv sync --dev`
4. Run the bot:

```bash
uv run -m src
```

## Acknowledgements

### Libraries, Tools, etc

- [Telethon Library](https://github.com/LonamiWebs/Telethon/)
- [FFmpeg](https://ffmpeg.org/)
- [aria2](https://aria2.github.io/)
- [yt-dlp](https://github.com/yt-dlp/yt-dlp)
- [Cyberdrop-DL](https://github.com/Cyberdrop-DL/cyberdrop-dl)
- [meteorjson](https://github.com/trailofbits/meteorjson)
- [regex](https://github.com/mrabarnett/mrab-regex)
- [search-engine-parser](https://github.com/bisohns/search-engine-parser)
- [PyMuPDF](https://github.com/pymupdf/PyMuPDF)
- [OCRmyPDF](https://github.com/ocrmypdf/OCRmyPDF)
- [tafrigh](https://github.com/ieasybooks/tafrigh)
- [TinyASR](https://github.com/yshalsager/tinyasr-python)
- [Waraqa](https://github.com/ieasybooks/waraqa) and [Waraqa Turath H96](https://github.com/Manny8777/waraqa-turath-h96)
- [SumoOCR tiny](https://github.com/docsumo/sumoOCR-tiny)
- [tahweel](https://github.com/ieasybooks/tahweel)
- [Plate](https://github.com/delivrance/plate)

## Resources

- [Quran.com](https://quran.com/)
- [Sunnah.one](https://sunnah.one/)
- [Exchange Rate API](https://exchangerate-api.com/)

## Development

This project uses several tools to streamline the development process:

### mise

[mise](https://mise.jdx.dev/) is used for managing project-level dependencies and environment variables. mise helps
ensure consistent development environments across different machines.

To get started with mise:

1. Install mise by following the instructions on the [official website](https://mise.jdx.dev/).
2. Run `mise install` in the project root to set up the development environment.

### UV

[UV](https://docs.astral.sh/uv/) is used for dependency management and packaging. It provides a clean,
version-controlled way to manage project dependencies.

To set up the project with UV:

1. Install UV by following the instructions on the [official website](https://docs.astral.sh/uv/getting-started/installation/).
2. Run `uv sync` to install project dependencies.

### Jurigged for Live Reload

[Jurigged](https://github.com/breuleux/jurigged) is used for live code reloading during development. This allows you to
see changes in your code immediately without manually restarting the application.

To use Jurigged:

1. Make sure you have installed the project dependencies using UV, including dev
   dependencies `uv sync --dev`.
2. Run the bot with Jurigged:

```bash
uv run jurigged -v -m src
```

## Internationalization (i18n)

- [Plate](https://github.com/delivrance/plate) library is used to translate the bot's messages.
- Translations are stored as JSON files in the `src/i18n/locales` directory, the default locale is `en_US`.
- To add a new language, create a new JSON file in the `src/i18n/locales` directory, with the corresponding language
  code, and translate the messages to that language.
- Set the `BOT_LANGUAGE` environment variable to the desired language code.
