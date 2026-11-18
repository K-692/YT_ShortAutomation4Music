# IamKrish Shorts Automation

A fully local macOS app that turns videos from
[@IamKrishMusic](https://www.youtube.com/@IamKrishMusic) into **two private YouTube Shorts a day**
(11:00 and 19:00 Asia/Kolkata). **Claude Sonnet makes the decisions:** which source video to download,
which 15–40 s section to cut, and what metadata to write. A local dashboard at
**http://127.0.0.1:8000** shows each stage and decision as it happens.

```
yt-dlp metadata ─┐
YouTube Analytics┼─► Claude ranks & picks source ─► yt-dlp downloads ONLY that video
YouTube trends ──┘          ▲  (if the download fails, Claude picks the next one)
                            │
librosa + ffprobe evidence ─┴─► Claude picks start/end ─► FFmpeg 1080×1920 render ─► ffprobe validation
                                                         ─► Claude metadata ─► private upload ─► privacy check
```

## Quick start

```bash
cp .env.example .env        # run.sh does this on first launch
# edit .env → set ANTHROPIC_API_KEY
./run.sh
```

`run.sh` activates `.venv`, checks FFmpeg, and starts the backend and scheduler as one process.
It runs until you press **Ctrl+C**. Then open http://127.0.0.1:8000.

### Requirements
* macOS with Python 3.11+ (`python3 --version`)
* FFmpeg + ffprobe. If they're missing: `brew install ffmpeg`
* An Anthropic API key
* Optional, but needed for analytics and uploads: a Google Cloud OAuth client

### Manual environment setup
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt   # runtime deps + pytest
```
Every Python command uses `.venv` (`.venv/bin/python …`).

## Google / YouTube setup (analytics, trends, private uploads)
1. In Google Cloud Console, create a project and enable **YouTube Data API v3** and **YouTube Analytics API**.
2. Configure the OAuth consent screen (External, Testing) and add your Google account as a test user.
3. Create an OAuth client ID of type **Desktop app**. Download the JSON to `credentials/client_secret.json`.
4. Authorize once (a browser window opens):
   ```bash
   .venv/bin/python scripts/authorize_youtube.py
   ```
   The refresh token is stored in `credentials/token.json` (chmod 600, git-ignored) and refreshed automatically.
   The script checks that the authorized channel matches `YOUTUBE_CHANNEL_ID`. If it doesn't match, uploads are refused.
5. Optional: set `YOUTUBE_API_KEY` for public reads (trends, video stats). Without it, the OAuth token is used.

Scopes: `youtube.upload`, `youtube.readonly`, `yt-analytics.readonly`.

## Dry-run → private uploads
* The app starts with `DRY_RUN=true`. A dry run does real discovery, real Claude decisions, the real download,
  analysis, rendering and metadata generation. It **never uploads**.
* Check a few dry runs in the dashboard, especially **Video Preview** and **Claude Decisions**.
* To switch to real private uploads, turn the dry-run toggle off under **Controls** (this needs the OAuth token), or set
  `DRY_RUN=false` in `.env`. The dashboard toggle is stored in SQLite and overrides `.env`.
* Every upload sets `privacyStatus=private` explicitly and never sets `publishAt`. Both the upload body builder and the
  uploader refuse anything else. After each upload, the **Privacy verification** stage reads the status back. If the
  video isn't private, the app forces it to private and notifies you. The app has no way to publish publicly.

## Dashboard
| Section | What it shows |
|---|---|
| Overview | Status (Running/Paused/Idle/Error), next slot, uploads today/total, failed runs, latest track, live progress |
| Live Activity | Timeline of all 11 stages with timestamps, durations, status, details and errors (live over SSE) |
| Claude Decisions | **Evidence limitations**, all candidates with Claude's rank/score/reasoning, selected source + thumbnail, download status, clip start/end over a loudness map with the alternatives considered, the frames Claude saw, metadata, analytics/trend evidence, and the raw JSON of every decision |
| Video Preview | Playable Short, track info, timestamps, resolution, duration, codecs, ffprobe checks, metadata, upload status |
| Upload History | Searchable list: track, source video, YouTube ID, date, privacy, result (optionally includes dry runs) |
| Logs | Persistent logs filterable by date, execution, level and text; streamed live |
| Controls | Pause/resume scheduler, run now, retry a failed run, dry-run toggle, output files (open in Finder), config summary |

Every event, stage, decision and log line is stored in SQLite (`data/automation.sqlite3`), so the full history is
still there after a restart.

## How decisions are made
**Source selection (Claude).** Python lists the channel's uploads with yt-dlp **metadata only** (`extract_flat`). It
filters for eligibility only: not already uploaded, length `MIN/MAX_SOURCE_SECONDS`, not live. It adds Data API or
yt-dlp metadata and collects Analytics (`channel==MINE`, last 365 days, per-video views, watch time, average view
duration and percentage, likes, shares, subscribers gained) and music trends (`chart=mostPopular`, category 10, for
`TREND_REGION_CODES`). Claude gets all of this as JSON, ranks every candidate (0–100), and picks rank 1. The reply is
schema-checked: the IDs must exist and the selected video must be rank 1. **Only then** is that one video downloaded.
If the download fails, Claude is told about the failure and picks the next candidate (up to `MAX_DOWNLOAD_ATTEMPTS`).

**Clip selection (Claude).** The Anthropic Messages API can't take raw audio or video. Claude does **not** listen to
the track or watch the full video, and the dashboard says so. Python collects evidence:
* 5-second bins with RMS loudness, onset strength and density, beat count, spectral centroid, transition novelty and
  a chroma/MFCC repetition score (how chorus-like a section is)
* tempo and beat times, detected transitions, and a few heuristic window *hints*
* real uploaded or auto captions (lyrics are never invented)
* description and chapters
* `CLAUDE_MAX_FRAMES` timestamped still frames, sent as images

Claude returns `start_seconds`/`end_seconds`, the section label, its reasoning, why the section beats the alternatives,
the alternatives it considered, a confidence value and the limitations it's aware of. Python validates 15–40 s within
the track. If the answer is invalid, Claude is asked to fix it. FFmpeg then trims at exactly those timestamps.

**Metadata (Claude).** 3–5 title options, one recommended title, a description, hashtags (`#Shorts` is added if
missing) and a strategy explanation. All of it is schema- and rule-validated.

All Claude calls use `CLAUDE_MODEL` (default `claude-sonnet-5-5`) with
`output_config={"effort": "medium", "format": {"type": "json_schema", ...}}`.

## Rendering
1080×1920, 30 fps, H.264 High/yuv420p + AAC 48 kHz, `+faststart`. The source video is fitted without cropping over a
blurred, darkened fill of itself, so there are no black bars and nothing aggressive is cut off. Each Short has:
* track title and artist
* timed lyrics/captions (ASS via libass) when they exist
* an animated waveform (`VISUALIZER_STYLE=waves`) or frequency bars (`bars`)
* your handle and a progress bar
* fade in/out

Colors, fonts and handle are set in `.env`. ffprobe then checks resolution, codecs, container, 15–40 s duration,
that the duration matches Claude's decision, and A/V sync.

## Scheduling & reliability
* Slots `SCHEDULE_SLOTS=11:00,19:00` in `TIMEZONE=Asia/Kolkata`. A slot runs only if the app is awake within
  `SLOT_GRACE_MINUTES`. Slots missed during sleep or shutdown are recorded as *skipped*, with no catch-up uploads.
* A unique `slot_key` per slot in SQLite prevents duplicates. Only one run happens at a time. A file lock
  (`data/app.lock`) blocks a second app instance. Runs cut short by a crash are marked failed at the next start.
* Each upload is tagged `iksrc<sourceId>`. Before uploading, the channel's recent uploads are checked for that tag, so
  a retry after an interrupted upload records the existing video instead of uploading it again. A source that's been
  uploaded once is never used again. `MAX_DAILY_UPLOADS` caps live uploads per day.
* Uploads are resumable (8 MB chunks) with exponential backoff on 5xx and network errors. Google calls retry on
  429/5xx/rate-limit errors. The Anthropic SDK retries 5 times. yt-dlp retries fragments.
* **Retry** on a run that failed during upload reuses its validated render and Claude decisions, with no new
  download or Claude calls. Other failed runs are retried from the start.
* Logs rotate (`logs/app.log`, 5 MB × 7). Secrets (API keys, OAuth tokens, client secrets) are scrubbed from every log line.
* macOS notifications appear **only** when something fails or needs your attention: a failure, no eligible tracks,
  OAuth problems, or a privacy fix.
* Ctrl+C shuts down cleanly. An in-progress FFmpeg render is stopped and the run is marked cancelled.
* The server binds to `127.0.0.1` only, and middleware rejects requests that aren't from localhost.

## Tests
```bash
.venv/bin/python -m pytest -q
```
All external services (Anthropic, YouTube, yt-dlp) are mocked, so tests never upload or call any API. FFmpeg and
librosa run for real on a synthetic clip. The tests cover:
* the end-to-end dry run
* Claude re-selection after a failed download
* clip-repair loop
* private-only upload body, no track reuse, daily cap, forced-private fix
* no-eligible-track skip
* retry resumes at upload
* scheduler due/missed/paused/overlap logic
* migrations
* secret redaction
* API endpoints

## Layout
```
app/config.py            settings from .env
app/db.py                SQLite schema/migrations + helpers
app/scheduler.py         slots, run manager, overlap/duplicate prevention
app/server.py            FastAPI API, SSE stream, static dashboard, media
app/pipeline/runner.py   stage orchestration + persistence
app/pipeline/decisions.py  Claude prompts + business-rule validation
app/pipeline/claude_client.py  structured-output JSON calls + repair loop
app/pipeline/sources.py  yt-dlp discovery (metadata only) and download
app/pipeline/analysis.py librosa/ffmpeg evidence extraction, captions, frames
app/pipeline/render.py   FFmpeg filtergraph + ffprobe validation
app/pipeline/youtube_api.py OAuth, analytics, trends, private upload, verification
app/static/              dashboard (HTML/CSS/JS)
scripts/authorize_youtube.py one-time OAuth
data/ logs/ credentials/ git-ignored local state
```

## Rights
Only videos from the configured channel are processed. The downloader checks each video's `channel_id` before
downloading. Several uploads on the channel are remixes of other artists' songs. Make sure you have the rights to
re-cut each one, or list its video ID in `EXCLUDE_VIDEO_IDS` to keep it out.
