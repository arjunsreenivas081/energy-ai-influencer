# Volt: autonomous AI-in-Energy Reels pipeline

Every 24 hours this project finds the day's best AI-in-energy story, fact-checks it, writes a ~60 s script, localises it
(English, Hindi, Malayalam and Spanish by default), renders a 9:16 Reel with a lip-synced AI presenter, B-roll and kinetic
captions, and either publishes it to Instagram or hands you a ready-to-upload folder (video, caption, source comment).

```
RSS feeds ─► filter/dedupe/cluster ─► editor rank ─► FACT-CHECK ─► script (EN) ─► per language:
 localise + 4 gates ─► voice+timestamps ─► presenter ─► B-roll ─► captions ─► ffmpeg render ─► validate ─► Instagram
```

## Start here
**Free, no credit card:** follow **[FREE_SETUP.md](FREE_SETUP.md)**. It uses the Gemini free tier, free Edge voices, the built-in
robot presenter and manual Instagram upload.

Quick self-test with no accounts at all (fictional sample news, never posts):
```bash
pip install -r requirements.txt        # also needs ffmpeg
python -m energy_reel doctor --dry-run
python -m energy_reel run --dry-run --langs en,ml,es   # ~2 min; writes output/dry-<date>/<lang>/reel.mp4
python -m pytest -q                                    # 42 tests (a few minutes: they render real video)
```
The offline mock only has English, Malayalam and Spanish translations, so Hindi *fails by design* in a dry run
(the gate refuses untranslated text).

## Provider options (config.yaml)
| Part | Free (default) | Alternatives |
|---|---|---|
| LLM `llm.provider` | `gemini` | `groq` / `openai` (compatible endpoints, set `llm.base_url`), `anthropic` (paid) |
| Voice `tts.provider` | `edge` | `elevenlabs` (paid, voice cloning) |
| Presenter `avatar.provider` | `local` robot | `heygen` (paid photoreal; falls back to the robot on failure) |
| B-roll `broll.provider` | `pexels` (free key) or generated backgrounds | |
| Posting `publish.enabled` | `false`: you upload `reel.mp4` | `true`: Instagram Graph API |

### Instagram auto-posting setup (optional)
Professional (Business/Creator) account linked to a Facebook Page, a Meta developer app with `instagram_content_publish`
(`instagram_basic`, `pages_show_list`), and a **long-lived token (~60 days; refresh before expiry, as a failure alerts you
but nothing posts)**. Publishing needs app review for production use. Multiple languages can go to one account or to one
account each (`ig_user_id_env` / `ig_token_env` per language in `config.yaml`).

## How it keeps content accurate

| Layer | What it blocks |
|---|---|
| Claims must carry a **verbatim** quote from the article | invented facts |
| Numbers in a claim must appear in its evidence | misquoted figures |
| Corroboration only from a **different outlet whose text isn't a copy** (5-gram similarity) | one press release counted as five sources |
| Corroborating quotes also verified verbatim, with matching numbers | fake "support" |
| Any contradiction between outlets | disputed stories |
| Script may only use verified claims, only their numbers, must credit the source, no hype words | embellishment |
| Translation: same beats, **identical number multiset**, protected terms (GPU, LiDAR...), correct script, source credited, blind back-translation compared to the original | meaning drift in other languages |
| Rendered file: H.264/AAC, 9:16, duration and size checks | rejected uploads |

When a gate fails the system retries with feedback, then **skips that story/language and alerts you**. It never lowers the bar.
If no story passes, nothing is posted that day (`no_story`, a warning alert, exit code 1).

## Error handling
Retries with backoff on 429/5xx/timeouts; token-safe logs; auth failure stops further posts and alerts; one broken
feed or language doesn't stop the others; HeyGen/Pexels outages degrade the look, not the schedule; per-stage checkpoints
make re-runs resume (**no duplicate posts**: the Instagram container/media ids are checkpointed); a lock file prevents
overlapping runs; corrupt state is backed up and rebuilt; healthcheck ping on success / `/fail` on failure, and a silent
no-run is caught by the dead-man's switch.

## Configuration highlights (`config.yaml`)
Languages (add a block; set `wps`, font, script regex), feeds and tiers, keyword filters, fact-check strictness, script
length window, voice/pronunciation overrides, caption style, render quality, hashtags, alerts. Terms in
`protected_terms` must survive translation.

## Things to check before relying on it
* **Verify the RSS URLs** in `config.yaml`; publishers change them. Reuters/Bloomberg have no free RSS: add a licensed API as another feed source.
* **Have a native speaker review the first week of each language** (voices and wording). Automated back-translation catches drift, not awkward phrasing.
* Gemini, Edge voices, Pexels, HeyGen and Instagram could not be called from the build sandbox (offline); they are covered by tests with fakes. Run `python -m energy_reel doctor --online` first: it checks the LLM and every voice for real.
* **Disclosure and licensing:** captions label the presenter as AI-generated (keep it, and enable Instagram's "AI info" label where available). Use a stock/consented avatar and voice, never a real person's likeness without permission. Add royalty-free music only if you hold the licence (`render.music_file`).
* Quoting and linking sources is fine; the pipeline writes original summaries and never reuses article text or images.
* Fact-checking here is automated cross-referencing among outlets, not independent truth. It reduces, not removes, the risk of publishing errors. Consider an approval step (`--no-publish` plus manual upload) for sensitive topics.

## Layout
`energy_reel/` ingest · factcheck · script · localize · tts · avatar · broll · captions · render · publish · pipeline · alerts · doctor · mock; `tests/`; `fixtures/` (fictional); `.github/workflows/daily.yml`.
