# Music Shorts Automation

A local macOS app for **any musician with a YouTube channel**. It turns your music videos into short vertical clips
and posts them:

* **YouTube Shorts**: uploaded as **private**, on a daily schedule.
* **Instagram Reels** (optional): published automatically, or after you approve each one.

**Claude Sonnet makes the decisions:**
* which of your videos to use
* which 15–40 s section to cut
* the titles, description, hashtags and Instagram caption

A local dashboard shows every stage and every Claude decision as it happens.

You don't have to hardcode or edit anything. You enter your channel, keys and preferences once in the dashboard's
**Setup** page. They're saved permanently and reused every time the app starts.

```
yt-dlp metadata ─┐
YouTube Analytics┼─► Claude ranks & picks source ─► yt-dlp downloads ONLY that video
YouTube trends ──┘          ▲  (if the download fails, Claude picks the next one)
                            │
librosa + ffprobe evidence ─┴─► Claude picks start/end ─► FFmpeg 1080×1920 render ─► ffprobe validation
   ─► Claude metadata ─► private YouTube upload ─► privacy check ─► Instagram Reel (optional)
```

## Quick start
```bash
git clone https://github.com/K-692/YT_ShortAutomation4Music.git
cd YT_ShortAutomation4Music
./run.sh
```
Open **http://127.0.0.1:8000**. The first time, the app takes you to **Setup**:

1. **YouTube channel**: paste your channel URL (`https://www.youtube.com/@yourhandle`) and click **Verify channel**.
2. **Claude**: paste your Anthropic API key (from console.anthropic.com) and click **Test API key**.
3. Click **Save settings**, then **Run now**. The first runs are dry-runs: everything happens except uploading.
4. Optional: connect YouTube (needed for analytics and uploads) and Instagram, as described below.
5. When you're happy with the dry-runs, turn **Dry-run** off under **Controls**.

`run.sh` creates `.venv` if needed, checks FFmpeg, and starts the backend and scheduler as one process. It runs
until you press **Ctrl+C**. To keep it running, leave the terminal open (and the Mac awake at slot times).

### Requirements
* macOS with Python 3.11+
* FFmpeg + ffprobe. If they're missing: `brew install ffmpeg`
* An Anthropic API key
* Optional: a Google Cloud OAuth client (YouTube) and an Instagram professional account

## Where your settings are stored
| What | Where | Survives restart |
|---|---|---|
| Channel, branding, schedule, limits, Instagram options | SQLite `data/automation.sqlite3` | ✓ |
| Anthropic key, YouTube API key, Instagram token | **macOS Keychain** (service `music-shorts-automation`); falls back to `data/secrets.json` (chmod 600) if the Keychain isn't available | ✓ |
| Google OAuth client + refresh token | `credentials/client_secret.json`, `credentials/token.json` (chmod 600) | ✓ |

The dashboard never displays saved secrets. It only shows whether a secret is set and its last 4 characters.
Settings saved in Setup override `.env`. `.env` is optional and only needed for `PORT`/`DATA_DIR` or headless
defaults (see `.env.example`). Nothing here is committed to git.

## Connecting YouTube (analytics, trends, private uploads)
1. In Google Cloud Console, create a project and enable **YouTube Data API v3** and **YouTube Analytics API**.
2. Set up the **OAuth consent screen** (External). Add your Google account as a test user.
3. Create an **OAuth client ID** of type **Desktop app** and download its JSON.
4. In the dashboard, go to **Setup → YouTube API access**:
   1. Click **Upload OAuth client JSON** and choose the file you downloaded.
   2. Click **Connect YouTube** and approve access in the browser window that opens.

The refresh token is stored and refreshed automatically. If the connected account isn't the channel you set up,
uploads are refused. There's also a command-line option: `.venv/bin/python scripts/authorize_youtube.py`.
Optionally, add a **YouTube Data API key** for public data such as trends.

## Connecting Instagram (Reels)
> ⚠️ **Instagram has no private or draft upload.** A published Reel is visible on your account straight away.
> Instagram is **off by default** and is never used during dry-runs. Choose **approval** mode to review each Reel
> and click *Publish to Instagram* yourself, or **automatic** to publish right after each YouTube upload.

You need an Instagram **professional account** (Business or Creator) and a Meta app:

1. At developers.facebook.com, create an app and add the **Instagram** product
   (*API setup with Instagram login*).
2. Add your Instagram account as a tester and generate a **long-lived access token** with these permissions:
   * `instagram_business_basic`
   * `instagram_business_content_publish`
3. In the dashboard, go to **Setup → Instagram Reels**:
   1. Paste the token and click **Test Instagram**. Your user ID and username are detected automatically.
   2. Pick a mode and turn on **Publish Reels to Instagram**.
   3. Save.

Tokens from Instagram Login (`graph.instagram.com`) are **refreshed automatically** every 7 days, so they don't
reach the 60-day expiry. If your token comes from Facebook Login (an Instagram account linked to a Facebook Page),
set the API host to `graph.facebook.com` and enter your Instagram user ID.

How the upload works: the app creates a `REELS` container with `upload_type=resumable` and uploads the MP4 straight
from your Mac to `rupload.facebook.com`, so no public hosting is needed. It then waits until Instagram finishes
processing, publishes, and records the permalink. Before publishing it checks your publishing quota. Claude writes
the Instagram caption alongside the YouTube metadata.

## Dashboard
| Section | What it shows |
|---|---|
| Overview | Status (Running / Paused / Idle / Error / Setup required), next slot, uploads, Instagram Reels, failed runs, latest track, live progress |
| Live Activity | Timeline of all 12 stages with timestamps, durations, status, details and errors (live over SSE) |
| Claude Decisions | **Evidence limitations**; every candidate with Claude's rank, score and reasoning; the selected source; the clip over a loudness map, with the alternatives considered and the frames Claude saw; metadata; analytics and trend evidence; raw JSON |
| Video Preview | Playable Short, timestamps, resolution, codecs, ffprobe checks, metadata, and an **Instagram card** (caption, status, *Publish to Instagram*) |
| Upload History | Searchable list of YouTube and Instagram uploads (and, optionally, dry-runs) |
| Logs | Persistent logs, filterable by date, run, level and text; streamed live |
| Controls | Pause/resume, run now, retry failed run, dry-run toggle, output files, config summary |
| Setup | Every setting, with connection tests, saved permanently |

## How decisions are made
**Source selection (Claude).** Python lists your channel's uploads with yt-dlp **metadata only**. It filters them
for eligibility only:
* not already uploaded to YouTube
* source length within `min/max source length`
* not live
* not in your exclude list

It then collects analytics (`channel==MINE`, the last 365 days) and music trends (`chart=mostPopular`, music
category, in your regions). Claude ranks every candidate from 0 to 100 and picks one. **Only that video is
downloaded.** If the download fails, Claude chooses the next one.

**Clip selection (Claude).** Claude can't hear audio or watch the full video, and the dashboard says so.
Instead it gets:
* 5 s bins of loudness, onsets, beats, brightness, transitions and repetition (how chorus-like a section is)
* tempo and beat times
* real captions only
* the description and chapters
* timestamped still frames

It returns start/end times with its reasoning and the alternatives it considered. Python checks that the clip is
15–40 s long and inside the track, and FFmpeg trims at exactly those timestamps.

**Metadata (Claude).** 3–5 title options and a recommended title, a description, hashtags (`#Shorts` is added if
missing), an Instagram caption, and a strategy note. Everything is checked against a schema and the rules above.

Every Claude call uses the model you set (default `claude-sonnet-5-5`) with
`output_config={"effort": <effort>, "format": {"type": "json_schema", ...}}`.

## Rendering
* **Format:** 1080×1920, 30 fps, H.264/AAC, MP4, `+faststart`. This meets both YouTube Shorts and Instagram Reels
  requirements.
* **Layout:** your video sits uncropped over a blurred fill of itself, so there are no black bars.
* **On screen:** title and artist, timed lyrics when captions exist, a waveform or frequency-bar visualizer, your
  handle, and a progress bar.
* **Branding:** colors, fonts, visualizer and encoder preset are set in Setup.

## Scheduling & reliability
* **Slots:** set in your time zone (default 11:00 and 19:00). Slots missed while the Mac was asleep or off are
  recorded as *skipped*, with no catch-up. Nothing runs until Setup is complete.
* **No duplicate or overlapping runs:** a unique slot key, one run at a time, and a process lock.
* **YouTube uploads:**
  * always `privacyStatus=private`, never `publishAt`, and verified after upload
  * resumable, with backoff, and tagged per source so the same source is never uploaded twice
  * capped at the daily upload limit
* **Instagram:**
  * a source is never published twice
  * if publishing fails, **Retry** skips the YouTube upload that already succeeded and reuses Instagram's
    already-processed container
* **Logs:** rotating, with secrets (Anthropic, Google and Instagram tokens) scrubbed from every line.
* **Notifications:** macOS notifications appear only for failures or when you need to act.
* **Network:** the server binds to `127.0.0.1` only, and requests from other hosts are rejected.

## Tests
```bash
.venv/bin/python -m pytest -q
```
Anthropic, YouTube, Instagram and yt-dlp are all mocked, and secrets use a temporary file store, never your
Keychain. FFmpeg and librosa run for real on a synthetic clip. The tests cover:
* the full pipeline, download-failure re-selection and clip repair
* private-only uploads, track reuse and daily limits
* Setup persistence across restarts, validation and secret masking
* Instagram: automatic, approval, failure + retry, and the Graph API request flow
* the scheduler and the API

## Rights
Only your own channel's uploads are processed. The downloader checks each video's channel ID before downloading.
If a video is a remix or cover you don't have the rights to re-cut, add its ID to **Setup → Source selection →
Never use these video IDs**.
