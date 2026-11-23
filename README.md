# Music Shorts Automation

A local macOS app for **any musician with a YouTube channel**. It turns your music videos into short vertical clips
and posts them:

* **YouTube Shorts**: uploaded on a daily schedule, **private** by default (optionally public).

**An LLM (Groq, `openai/gpt-oss-120b`) makes the decisions:**
* which of your videos to use
* which 15–40 s section to cut
* the title, description and hashtags

A local dashboard shows every stage and every the model decision as it happens.

You don't have to hardcode or edit anything. You enter your channel, keys and preferences once in the dashboard's
**Setup** page. They're saved permanently and reused every time the app starts.

```
yt-dlp metadata ─┐
YouTube Analytics┼─► the model ranks & picks source ─► yt-dlp downloads ONLY that video
YouTube trends ──┘          ▲  (if the download fails, the model picks the next one)
                            │
librosa + ffprobe evidence ─┴─► the model picks start/end ─► FFmpeg 1080×1920 render ─► ffprobe validation
   ─► the model metadata ─► private YouTube upload ─► privacy check
```

## Quick start
```bash
git clone https://github.com/K-692/YT_ShortAutomation4Music.git
cd YT_ShortAutomation4Music
./run.sh
```
Open **http://127.0.0.1:8000**. The first time, the app takes you to **Setup**:

1. **YouTube channel**: paste your channel URL (`https://www.youtube.com/@yourhandle`) and click **Verify channel**.
2. **AI model**: paste your Groq API key (from console.groq.com → API Keys) and click **Test API key**.
3. Click **Save settings**, then **Run now**. The first runs are dry-runs: everything happens except uploading.
4. Optional: connect YouTube (needed for analytics and uploads), as described below.
5. When you're happy with the dry-runs, turn **Dry-run** off under **Controls**.

`run.sh` creates `.venv` if needed, checks FFmpeg, and starts the backend and scheduler as one process. It runs
until you press **Ctrl+C** or close the dashboard tab: about 12 seconds after the last tab closes, the app stops
and cancels any run in progress (a page reload is fine). Turn this off in Settings → "Stop the app when the
dashboard tab is closed" if you want scheduled runs without a tab open. To keep it running, leave the terminal open (and the Mac awake at slot times).

### Requirements
* macOS with Python 3.11+
* FFmpeg + ffprobe. If they're missing: `brew install ffmpeg`
* A Groq API key (free tier available at console.groq.com)
* Optional: a Google Cloud OAuth client (YouTube)

## Where your settings are stored
| What | Where | Survives restart |
|---|---|---|
| Channel, schedule, limits | SQLite `data/automation.sqlite3` | ✓ |
| Groq key, YouTube API key | **macOS Keychain** (service `music-shorts-automation`); falls back to `data/secrets.json` (chmod 600) if the Keychain isn't available | ✓ |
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

## Dashboard
* **Home:** status, the latest Short with a player, history, and an activity log.
* **Settings:** upload on/off, the daily schedule, and your channel, keys and limits. Everything is saved permanently.

## How decisions are made
**Source selection (model).** Python lists your channel's uploads with yt-dlp **metadata only**. It filters them
for eligibility only:
* not already uploaded to YouTube
* source length within `min/max source length`
* not live
* not in your exclude list

It then collects analytics (`channel==MINE`, the last 365 days) and music trends (`chart=mostPopular`, music
category, in your regions). The model ranks every candidate from 0 to 100 and picks one. **Only that video is
downloaded.** If the download fails, the model chooses the next one.

**Clip selection (model).** the model can't hear audio or watch the full video, and the dashboard says so.
Instead it gets:
* 5 s bins of loudness, onsets, beats, brightness, transitions and repetition (how chorus-like a section is)
* tempo and beat times
* real captions only
* the description and chapters
* timestamped still frames

It returns start/end times with its reasoning and the alternatives it considered. Python checks that the clip is
15–40 s long and inside the track, and FFmpeg trims at exactly those timestamps.

**Metadata (model).** 3–5 title options and a recommended title, a description, hashtags (`#Shorts` is added if
missing), and a strategy note. Everything is checked against a schema and the rules above.

Every decision call uses the model you set (default `openai/gpt-oss-120b` on Groq) with
`reasoning_effort` set from Setup and a `json_schema` response format. The model reads text only, so still frames
are not sent; the dashboard lists that as an evidence limitation.

## Rendering
* **Format:** 1080×1920, 30 fps, H.264/AAC, MP4, `+faststart`. This meets YouTube Shorts requirements.
* **Look:** the original video, centre-cropped to 9:16. No text, visualizer or overlays are added; the audio gets a
  short fade in and out.

## Scheduling & reliability
* **Slots:** set in your time zone (default 11:00 and 19:00). Slots missed while the Mac was asleep or off are
  recorded as *skipped*, with no catch-up. Nothing runs until Setup is complete.
* **No duplicate or overlapping runs:** a unique slot key, one run at a time, and a process lock.
* **YouTube uploads:**
  * `privacyStatus=private` by default; set "Who can see uploaded Shorts" to `public` in Settings to publish
    immediately. Never `publishAt`/unlisted, and the privacy is verified (and corrected) after upload
  * resumable, with backoff, and tagged per source so the same source is never uploaded twice
  * capped at the daily upload limit
* **Logs:** rotating, with secrets (Groq and Google tokens) scrubbed from every line.
* **Notifications:** macOS notifications appear only for failures or when you need to act.
* **Network:** the server binds to `127.0.0.1` only, and requests from other hosts are rejected.

## Tests
```bash
.venv/bin/python -m pytest -q
```
Groq, YouTube and yt-dlp are all mocked, and secrets use a temporary file store, never your
Keychain. FFmpeg and librosa run for real on a synthetic clip. The tests cover:
* the full pipeline, download-failure re-selection and clip repair
* private-only uploads, track reuse and daily limits
* Setup persistence across restarts, validation and secret masking
* the scheduler and the API

## Rights
Only your own channel's uploads are processed. The downloader checks each video's channel ID before downloading.
If a video is a remix or cover you don't have the rights to re-cut, add its ID to **Setup → Source selection →
Never use these video IDs**.
