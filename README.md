# Daddy WinGo Telegram Board

Python polling bot for a Telegram board with per-user prediction channels, required-channel gate, recorded (never auto-approved) join requests, user referrals, prediction access limits, recurring predictions, owner tools, and a welcome/leave image.

> **Important safety note:** lottery outcomes are random and the supplied heuristic is not validated. Predictions are not guarantees or financial advice; never advertise a fixed hit rate.

## Security first

A bot token was included in the original request. Treat it as compromised: open **@BotFather**, revoke/regenerate that token, then put the new value in `BOT_TOKEN` in Railway Variables. Do not paste tokens into source code or chat. Set `OWNER_ID` to your own numeric Telegram user ID. There is intentionally no embedded token or owner ID.

## Deploy to Railway

1. Push this repository to your GitHub account (or use Railway's repository deployment flow) and create a Railway project from the repository.
2. Add a **Worker** service (not a public web service). The included `Procfile` runs `python -u main.py`; Railway installs `requirements.txt` automatically. If a start command is required, use `python -u main.py`.
3. Add these variables in the service's **Variables** page:
   - `BOT_TOKEN` = newly generated BotFather token (secret)
   - `OWNER_ID` = your numeric Telegram user ID (digits only)
   - `TIMEZONE` = `Asia/Kolkata`
   - `FREE_PREDICTIONS` = `6`
   - `REFERRALS_REQUIRED` = `2`
   - `DATABASE_PATH` = `/data/bot.sqlite3`
   - `REQUIRED_CHANNELS` = optional initial gate list, syntax below
4. Add a Railway **Volume** to the worker mounted at `/data`. Without a persistent volume the SQLite database can be lost on redeploy/restart, including referral counts, users, channels, and schedules.
5. Deploy and inspect the worker logs for `Starting long polling`. Set `BOT_USERNAME` to the bot's public username (without `@`) so referral links work. Only run one worker replica for this bot token; multiple polling replicas conflict.
6. Add the bot as an administrator to each gate channel, with permission to see join requests. For each user's destination channel, the user must add the bot as an administrator with **Post Messages** enabled. Channel membership checking works best when the bot is an administrator in the required channels too. The **CHANNELS** board contains only **ADD CHANNEL**, **REMOVE CHANNEL**, **START AUTO PREDICTION**, and **SET TIME PREDICTION**; start/time actions ask which saved channel to control.
7. Test `/start`, submit a join request to each approval-required gate, and press **I JOINED — CHECK**. Once the bot has received each request, it verifies the request without waiting for approval; it sends no join-request notification and does **not** approve it. As owner, use **OWNER PANEL → GRANT ACCESS** or `/grant USER_ID` to grant manual channel access. Revoke with **OWNER PANEL → REVOKE ACCESS** or `/revoke USER_ID`; revocation disables that user's channel auto mode and schedules.

For local use: `python -m venv .venv`, activate it, `pip install -r requirements.txt`, copy `.env.example` to `.env`, enter fresh credentials, then `python main.py`.

### Telegram API rate limits / connectivity

On boot the worker **starts polling immediately** (a "normal start"): it does not wait on diagnostic API calls. A single best-effort `getMe` runs in the background and logs the bot's `@username` and id — if that username is not the bot you are messaging, the token in Railway is wrong. A leftover webhook is cleared automatically the first time polling reports a `409` conflict (polling and webhooks are mutually exclusive). The worker uses pyTelegramBotAPI 4.37.1 so inline buttons can serialize `style="success"` (green), and a 60-second request / 55-second long poll in a controlled `getUpdates` loop that honors Telegram's exact `retry after` value for 429 responses rather than retrying every few seconds. Use an up-to-date Telegram client to see button colors. Network errors use a 30-second starting backoff (up to 300 seconds), and long-poll HTTP reads allow 75 seconds by default.

**`429 Too Many Requests` on the very first poll almost always means another process is using the same bot token, or Telegram is throttling the host IP.** Check, in this order:

1. **30-second test:** open `https://api.telegram.org/bot<BOT_TOKEN>/getMe` in your own browser/phone (do not share the token).
   - `{"ok":true,...}` → the token is fine; **Railway's egress IP is throttled**. Change the Railway region, or set `TELEGRAM_PROXY` to route calls through a clean IP.
   - `{"ok":false,"error_code":429,...}` → the **bot/token is flood-controlled** by another client. Stop every other process using the token and revoke/regenerate it.
2. Stop any local copy (`python main.py`) and any other Railway service/old deployment using the same `BOT_TOKEN`. Only one poller is allowed per token.
3. If the token was ever shared or pasted anywhere (it was included in the original request), revoke it in **@BotFather → /revoke**, then paste the new token into Railway Variables and redeploy. A leaked token can be polled by someone else and will keep causing 429/409.
4. If the logs show `Bot identity: @wrong_bot`, the token belongs to a different bot — generate/paste the correct one.
5. **If even `getMe` returns `429` on the first call**, the token is flood-controlled by another client (or Telegram is throttling the host). Revoke/regenerate it in @BotFather. If a **brand-new** token still gets `429` immediately, change the Railway region in **Settings → Region** (a shared egress IP can be throttled) and redeploy, or configure `TELEGRAM_PROXY`.

Handler exceptions are logged at `ERROR` (pyTelegramBotAPI normally swallows them at DEBUG), and every received update is logged, so `/start` problems are visible in **Deploy Logs**. Persistent Telegram-side throttling/network routing cannot be solved by changing the bot algorithm; try an alternate Railway region as a last resort. The bot token included in the original request should be revoked in @BotFather and replaced in Railway if that has not already been done.

## Variables

| Variable | Required | Meaning |
|---|---:|---|
| `BOT_TOKEN` | yes | Fresh token from BotFather. Keep secret. |
| `BOT_USERNAME` | yes for referral links | Public bot username without `@`; avoids a `getMe` API call during user actions. |
| `SKIP_DELETE_WEBHOOK` | no | Default `0`; a stale webhook is cleared on the first 409 conflict. Set to `1` only if you deliberately run a webhook elsewhere. |
| `TELEGRAM_PROXY` | no | Optional HTTP/HTTPS proxy URL for Telegram API calls, e.g. `http://user:pass@host:port`. Use when the host IP is throttled. |
| `TELEGRAM_CONNECT_TIMEOUT` | no | Telegram API connect timeout in seconds; default 15. |
| `TELEGRAM_READ_TIMEOUT` | no | Telegram API read timeout in seconds; default 75. |
| `OWNER_ID` | yes | Comma-separated numeric Telegram owner IDs; only these see owner commands/panel. |
| `TIMEZONE` | no | Timezone for daily schedule; default `Asia/Kolkata`. |
| `FREE_PREDICTIONS` | no | Free predictions per block; default 6. |
| `REFERRALS_REQUIRED` | no | Newly verified unique referrals required to unlock the next block; default 2. |
| `REQUIRED_CHANNELS` | no | Semicolon-separated `channel_id|display name|invite URL` entries. |
| `DATABASE_PATH` | no | SQLite file path; Railway volume path recommended: `/data/bot.sqlite3`. |
| `WELCOME_IMAGE` | no | Welcome/leave image path; defaults to bundled AI robot logo. |
| `WINGO_API_URL` | no | History API endpoint; defaults to the TrxWinGo 1M endpoint. The bot tries the corresponding `draw.ar-lottery02.com`, `draw.ar-lottery03.com`, and `draw.ar-lottery01.com` mirrors and validates/sorts issue-number results. |

Example `REQUIRED_CHANNELS` value (replace both IDs and links):

```text
-1001234567890|Main channel|https://t.me/+inviteA;-1001234567891|Updates|https://t.me/+inviteB
```

The bot's `getChatMember` membership check needs channel access/admin rights. Telegram only informs the bot of pending join requests when it is an administrator and the channel's invite link requires approval. The bot stores a matching `chat_join_request` update as evidence of a request, but never calls `approveChatJoinRequest`.

## Commands (the blue "/" menu)

The list is defined in **one place** in `main.py` (`BASE_COMMANDS` / `OWNER_COMMANDS`)
and is published to Telegram at startup by `register_command_menu()`. Add a command
there, implement it in `text_handler`, redeploy — nothing else to edit.

| Public | What it does |
|---|---|
| `/start` | welcome + main menu |
| `/stats` | my win/loss record |
| `/limits` | real file-size limit of this bot |
| `/help` | what every button does |
| `/cancel` | cancel the current step |

| Owner only | What it does |
|---|---|
| `/admin` | owner control panel |
| `/grant` `/revoke` | allow / block channel automation for a user id |
| `/findapi` | Bot API endpoint + file-limit diagnostics |
| `/addgate` `/removegate` | join-gate channels |
| `/boards` | every board channel, with its owner (owner only) |
| `/broadcast` | message every user |

Owners also get these in their own private menu (Telegram command scope per chat);
normal users never see the owner block. Every menu button also has a back button.

## User board

All inline menu buttons carry Telegram's `success` style (green); this requires pyTelegramBotAPI 4.37.1 and a current Telegram client. Buttons are laid out **two per row (left + right)**; when a board has an odd number of buttons the single leftover goes on its own last row, and every **◀ BACK** button is always alone on the bottom row. The `/start` welcome caption is only `👋 WELCOME, <profile name>!`; mathematical-bold profile letters are normalized into the small-caps font, and the extra board tagline/instruction is omitted.

- `/start` — welcome photo (uses the user's Telegram profile image when available; otherwise the bundled AI logo), gate channels, and menu.
- **CHANNELS** — only four channel actions are shown: **ADD CHANNEL**, **REMOVE CHANNEL**, **START AUTO PREDICTION**, and **SET TIME PREDICTION**. For referral-based channel access, the first channel unlocks after 3 verified unique referrals; every additional channel requires 2 more verified unique referrals (cumulative totals 3, 5, 7, and so on). A channel slot is consumed only when a new channel is successfully added; removing a channel does not refund that slot. Existing channels remain manageable, and owner-granted access remains an override. The bot shows the user's referral progress and tells them how many more referrals are needed. Adding a channel does not force a schedule; existing channels are not duplicated or reset when added again. Auto and scheduled prediction cards are sent directly to the selected channel with the bundled AI image and prediction text, without inline buttons. The start sticker also has no stop button. The bot sends the channel owner a private **STOP CHANNEL PREDICTION** button in the bot chat; pressing it stops that channel's auto session and schedule and sends the configured stop sticker to the channel. A correct prediction sends the win sticker, while a loss sends no win sticker. Channel auto sessions pause at a referral block limit and resume automatically after enough verified referrals are counted.
- **PREDICTIONS → WINGO TRX 1 MIN** — starts private automatic predictions for each new period and keeps running until the user presses **STOP AUTO PREDICTION**; users do not need a destination channel or to restart it for every period. At a referral block limit the session pauses (it does not turn off) and automatically resumes when the required verified referrals arrive. The default predictor uses the supplied five-rule frequency/momentum/cluster/zig-zag/dragon vote with its 20% flip and 5% previous-prediction stability rules.
- **REFERRALS** — a referred account must open the inviter's exact bot deep link (`?start=ref_ID`) and tap **I JOINED — CHECK** after membership is confirmed in each required channel or the bot has received a join request for each approval-required channel. Requests do not need approval; the bot only checks that each request was received. Existing accounts with no earlier referrer can be attributed to their first valid referral link; an existing attribution cannot be replaced, and each Telegram account counts at most once. The referral page shows both verified referrals and accounts waiting for verification. Referrers are notified after verification, including channel-unlock progress. **TOP UNLOCKED PREDICTIONS** ranks users by referral-unlocked prediction capacity and shows names only.
- Non-owner users receive `FREE_PREDICTIONS` predictions per block. After each block, the next block requires another `REFERRALS_REQUIRED` unique referrals (cumulative referral milestones); the owner is exempt from prediction limits.
- **SET TIME PREDICTION** — configure daily 24-hour times for a selected channel (e.g. `09:30, 18:45`, or `CLEAR`). Revoking permission clears schedules and disables auto posting.
- **REFERRAL LINK / TOP UNLOCKED PREDICTIONS / MY STATUS** — invitation, unlocked-prediction leaderboard, and account status.
- If a user leaves a tracked channel, the bot attempts a rejoin DM with the bundled image and gate invite buttons. They must have started the bot before Telegram allows a DM.

## Owner panel

**📡 BOARD CHANNELS** (owner only, also `/boards`) answers "how many channels are on the board, which channels, and whose board":
it shows the total, how many are active/paused, how many are on auto prediction, how many users own at least one channel,
then each owner with the name saved for every channel, its numeric chat id, its state, its schedule and `PUBLIC`/`PRIVATE`/`INVITE LINK`.
The list is capped (15 channels per owner, 3800 characters overall) so it always fits Telegram's message limit.
It is built purely from the database: no Telegram API call, no posts and no member lists are read.
Every value in it is already visible to the owner in the channel list, so it adds no new exposure.

The `/admin` panel header and the **🔒 OWNER PANEL** screen also show `BOARD CHANNELS: n (OWNED BY k USERS)`.
Normal users only ever see their own count on the **📢 CHANNELS** page (`YOUR CHANNELS: n (ACTIVE: m)`), never anyone else's.

The owner is configured by `OWNER_ID`; `/admin` and the **OWNER PANEL** button are owner-only. `/addgate` prompts for `channel_id | display name | invite URL`; `/removegate CHANNEL_ID` removes a gate; `/broadcast` prompts for a message. Grant channel/automation rights using `/grant USER_ID` or **GRANT ACCESS** in the panel; revoke them with `/revoke USER_ID` or **REVOKE ACCESS**. Permission is checked again during pending add/schedule flows and by the scheduler; revoked users' scheduled and automatic sends are disabled. The bot records join requests only for gate logic and does not send owner notifications or approve requests.


