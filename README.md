# Aurix Ticket Alerts

Posts upcoming Ticketmaster presales (concerts and sports) into Aurix's `#presale-alerts`.
Each alert shows when the presale starts, how to get in or the code, face value, and a flip score.

- Checks every 15 minutes (free, runs on GitHub Actions)
- Announces presales starting in the next 72 hours
- Posts a second "⏰ STARTING SOON" alert 30 minutes before each presale opens
- Never posts the same alert twice (it keeps a record in `state.json`)

## Setup (about 10 minutes)

### 1. Get a free Ticketmaster API key
1. Sign up at https://developer.ticketmaster.com (choose "Get Your API Key").
2. Open **My Apps**. The **Consumer Key** is your API key.

### 2. Put this folder on GitHub
1. Go to https://github.com/new. Name the repo `aurix-ticket-alerts` and set it to **Private**.
2. On the new repo page, click **uploading an existing file**. Drag in **everything in this folder**, including the `.github` folder.
   Mac hides dot-folders: in Finder, press **Cmd + Shift + .** to show them.
3. Click **Commit changes**.

### 3. Add the secrets
In the repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add:

| Name | Value |
|---|---|
| `TM_API_KEY` | your Ticketmaster Consumer Key |
| `DISCORD_WEBHOOK_URL` | In Discord: `#presale-alerts` → Edit Channel → Integrations → Webhooks → **Aurix Tickets** → **Copy Webhook URL** |
| `DISCORD_ROLE_ID` *(optional)* | To have HOT alerts ping Premium: turn on Developer Mode in Discord (User Settings → Advanced), then Server Settings → Roles → right-click **Premium** → Copy Role ID |

### 4. Turn it on
1. Open the **Actions** tab. If asked, click **I understand my workflows, go ahead and enable them**.
2. Click **Ticket alerts → Run workflow** to run it once now. Alerts should appear in `#presale-alerts` within a minute.
After that, it runs on its own every 15 minutes.

## Customize (edit the files on GitHub; changes apply on the next run)

- **`watchlist.json`**: artists and teams that always count as hot. Add whoever is trending.
- **`codes.json`**: add presale codes under `"codes"` as you get them. The key is a word in the presale's name, for example
  `"codes": { "sabrina carpenter artist": "EXAMPLECODE" }`. Every later alert whose presale name contains that text shows the code.
  `"how_to"` holds the access instructions shown when no code is on file (card presales, Verizon, Spotify, and so on).
- **`config.json`**:
  - `min_score`: raise it to 3 or 4 for fewer, higher-quality alerts. Set it to 0 to see every presale.
  - `announce_hours`: how far ahead to announce.
  - `reminder_minutes`: when the "starting soon" alert fires.
  - `segments`: add `"Arts & Theatre"` for Broadway and comedy.

## Flip score

| Signal | Points |
|---|---|
| On your watchlist | +4 |
| 3+ presale windows (2 windows = +1) | +2 |
| Playoff / finals / championship | +3 |
| Face value tops $200 | +1 |
| Big tour (8+ dates on sale) | +1 |

**5+ = 🔥 HOT FLIP**, 3–4 = 💰 FLIP WATCH, below that = 🎟️ PRESALE. The score is a demand signal, not a guarantee.
Before buying, check resale prices on StubHub or SeatGeek, and check each event's resale and transfer rules.

## Notes
- Ticketmaster doesn't publish presale codes in its data, so codes come from `codes.json`. Anyone you trust to edit the repo can add them.
  Members can also post codes in `#presale-codes`.
- Free API limit: 5,000 calls per day. One run uses at most about 20, so every 15 minutes is well within the limit.
- GitHub pauses scheduled workflows in repos with no activity for 60 days. The bot's own state commits normally count as activity.
  If alerts stop, open Actions and re-enable the workflow.

Test locally without posting:
```
TM_API_KEY=yourkey python3 alerts.py --dry-run
```

## Price errors (Slickdeals)

`deals.py` checks Slickdeals' public search feeds for posts reported as a
price mistake, pricing error or glitch, and posts them to #price-errors.

- On the server it runs with `--loop`: every 30 seconds it reads all the searches at once and
  posts each new error the moment it's found. Members' pings ride on the post; their DMs
  (/watch and /alerts) go out in the background right after, so the next post never waits.
  Speed settings in `/opt/aurix/.env`: `PRICE_ERRORS_EVERY_SEC` (default 30, min 15) and
  `PRICE_ERRORS_LOOP_MIN` (default 30; the loop then restarts to pick up new code).
- Each post logs a `[timing]` line with the seconds from listing to post
  (`tail -f /opt/aurix/logs/price-errors.log`). The last 50 are in `deals_state.json` under `timing`.
- Price drops from the other feeds: every deal a feed posts is remembered by product
  (`pricehist_state.json`, 30 days). If the same product later posts at 50%+ under its
  30-day low, or at a likely decimal slip, it's also posted to #price-errors.
  Tune it under `history` in `deals_config.json`.

- Secret `PRICE_ERRORS_WEBHOOK_URL`: the #price-errors channel webhook (required).
- Secret `PRICE_ERRORS_ROLE_ID`: optional role to ping when a post has 25+ thumbs.
- `deals_config.json`: searches, max age (24h), ping threshold, and an `exclude`
  list of words to skip (e.g. `"steam"` to drop video-game codes).
- `deals_state.json`: remembers what was posted so nothing repeats.
- Test without posting: `python3 deals.py --dry-run`

## Watchlists (/watch)

Members build a personal watchlist of up to 10 items with a max price:
`/watch add item: rtx 5080 max_price: 1100` (optional: `category`, `store`, `new_only`),
`/watch list`, `/watch remove number: 2`, `/watch pause` (pauses or resumes all), `/watch clear`.
When any feed posts a match, price errors included, the bot DMs them with
"Matched your watch: …". If their DMs are closed it uses a private thread in #settings instead
(or the channel in the worker variable `WATCH_THREAD_CHANNEL`). Premium only, like /alerts.
After pasting a new `stock_worker.js` into Cloudflare, open `https://<worker>.workers.dev/setup`
once so Discord shows the /watch command.
