# FREE setup guide (Windows first, Mac/Linux notes at the end)

Total cost: **₹0 / $0**. Nothing here needs a credit card.

| Job | Free tool used |
|---|---|
| Finding news | public RSS feeds of the news sites |
| Fact-check, script, translation | Google **Gemini free tier** (free key from AI Studio) |
| Voices (EN / HI / ML / ES) | Microsoft Edge neural voices via `edge-tts` (no key) |
| Presenter | built-in robot presenter **Volt**, mouth moves with the audio |
| B-roll | free **Pexels** key (optional; without it you get animated backgrounds) |
| Captions + video | `ffmpeg` (free) + fonts already included in `assets/fonts` |
| Posting to Instagram | **you upload by hand** (2 minutes/day); auto-posting is optional, see the end |

## Step 1. Extract
Right-click the zip → **Extract All** into a simple folder such as `C:\energy-reel`.
Avoid OneDrive/Desktop folders that sync, and avoid very long paths.

## Step 2. One-time setup (about 5 minutes)
Double-click **`setup.bat`**. It:
1. uses your **Python 3.12** (best choice; it falls back to another Python 3 if 3.12 is missing),
2. creates a private environment in `.venv` and installs the packages,
3. installs **ffmpeg** with `winget` if it is missing (then close the window and double-click `setup.bat` again),
4. creates your settings file `.env`,
5. runs a ~2 minute **offline self-test** with fictional news. When it ends with `Run ...: ok` the video part works.

If package installation fails on Python 3.14, run `setup.bat` after installing Python 3.12 (`py -0` lists what you have). I tested on Python 3.13 in my build environment; 3.12 is the safest, widely supported choice.

## Step 3. Get your free keys
1. **Gemini (required):** open https://aistudio.google.com/apikey → sign in with Google → **Create API key** → copy it.
2. **Pexels (optional, recommended):** https://www.pexels.com/api/ → sign up → copy the key. Gives real stock footage behind the presenter.
3. Open the file **`.env`** in Notepad and paste after the `=` sign, with no quotes and no spaces:
```
GEMINI_API_KEY=AIza...your key...
PEXELS_API_KEY=...your key...
```
Save. (Never share `.env` or upload it anywhere.)

## Step 4. Check everything
Open the folder in File Explorer, click the address bar, type `cmd`, press Enter, then:
```
.venv\Scripts\python -m energy_reel doctor --online
```
You want only ✓ lines. It tests Gemini, the voice of every language, and ffmpeg. A ✗ line tells you what to fix.
Then check the news sources:
```
.venv\Scripts\python -m energy_reel feeds
```
Delete any feed line from `config.yaml` that says FAILED (publishers change their feed addresses).

## Step 5. Your first real Reel
```
.venv\Scripts\python -m energy_reel run --langs en,ml
```
Takes roughly 10-15 minutes (the free Gemini tier needs pauses between requests, so do not close the window).
It prints the folder, for example `output\2026-12-18\ml\`, containing:

| File | Use |
|---|---|
| `reel.mp4` | the video (9:16, ready for Instagram) |
| `caption.txt` | paste as the caption |
| `sources_comment.txt` | paste as the first comment (links to the sources) |

**Watch it and read the captions before posting.** As a Malayalam speaker, you are the best check for the Malayalam script and voice. The program verifies numbers, names and meaning, but only a human can judge natural phrasing.
Add Hindi and Spanish when you are happy: `--langs en,ml,hi,es` (or just run with no `--langs`).

If it says `no_story`, no news item passed fact-checking that day (it needs the same news from two different outlets). That is the safety system working. You can choose a story yourself:
```
.venv\Scripts\python -m energy_reel run --urls https://site-one/article https://site-two/article-about-the-same-news
```

## Step 6. Post it
Copy `reel.mp4` to your phone (WhatsApp "Message yourself", Google Drive, USB cable). In Instagram: **+ → Reel →** pick the video → paste `caption.txt` → if Instagram offers an **AI label**, switch it on → share. Then paste `sources_comment.txt` as the first comment.
Use one account per language, or one account with several languages. Your choice.

## Step 7. Make it daily
Double-click **`schedule_daily.bat`** (default 08:00; or run `schedule_daily.bat 07:30` in `cmd`). Windows then runs the pipeline every day. The PC must be on and you must be logged in at that time. Each morning, open `output\<date>\` and post. Logs: `output\scheduler.log`.
To stop: `schtasks /Delete /TN "EnergyReelDaily" /F`.

## Free-tier things to know
* **Gemini limits** (requests per minute and per day) are shown in AI Studio and change over time. One run uses roughly 20-40 requests; the program spaces them out. If a model name disappears or has no free quota, it automatically tries other Flash models your key can use.
* Google may use free-tier prompts to improve its products. Only public news text is sent.
* **Edge voices** use an unofficial Microsoft service: free, good quality, but it can change or throttle. Each language has its own voice, so the presenter's voice differs per language (one consistent voice per language).
* The presenter is a cartoon robot, not a human face. A photoreal talking avatar needs a paid service.
* Pexels clips are free to use; the caption credits Pexels. Do not add copyrighted music.
* This is automated cross-checking between news sites, not absolute truth. Keep the AI disclosure in captions and review before posting.

## Troubleshooting
| Message | Fix |
|---|---|
| `GEMINI_API_KEY ... MISSING` | key not saved in `.env` (no spaces/quotes) |
| `LLM rejected the API key` | create a new key in AI Studio |
| `No usable Gemini model ... DAILY` | free quota used today; run again tomorrow |
| immediate 429 on a brand-new key | some regions/accounts need billing enabled for Gemini; try another Google account, or in `config.yaml` set `llm.provider: groq`, `llm.model: llama-3.3-70b-versatile`, `llm.api_key_env: GROQ_API_KEY` and add a free key from console.groq.com to `.env` as `GROQ_API_KEY=` (weaker for Malayalam) |
| `voice check failed` | check your internet; try again in a few minutes |
| boxes instead of Malayalam/Hindi letters | keep the `assets\fonts` folder next to `config.yaml` |
| `ffmpeg not found` | run `winget install Gyan.FFmpeg`, close and reopen the window |
| `another run holds ...\.lock` | a run is still going, or delete `output\.lock` if a run crashed |

Re-running the same day is safe: finished steps are reused, nothing is repeated or duplicated.

## Optional later: automatic posting
Set `publish.enabled: true` in `config.yaml` and fill `IG_USER_ID` and `IG_ACCESS_TOKEN` in `.env`. The Instagram Graph API is free but needs an Instagram Business/Creator account linked to a Facebook Page and a Meta developer app (see README, "Instagram setup"). Skip this until the manual routine works.

## Mac / Linux
`bash setup.sh` instead of `setup.bat`, `.venv/bin/python -m energy_reel ...` instead of `.venv\Scripts\python ...`, and for daily runs add a cron line: `0 8 * * * /full/path/to/run_daily.sh`.
