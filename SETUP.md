# Agon - setup

The bot runs on GitHub Actions every hour at :07 UTC. Each run trades (or dry-runs), saves its state to the repo,
pulls the real trade history from Propr and publishes the dashboard to GitHub Pages.

The repo is **public**: anyone can see the code, the trade log and the dashboard. Your API key is NOT public:
it lives in GitHub Secrets and is masked in logs. Never put it in a file.

## 1. Repo
1. github.com → **New repository** → name `agon` → **Public** → create (empty).
2. Upload this folder: `ema_flip_bot.py`, `dashboard.py`, `dashboard_template.html`, `README.md`, `SETUP.md`,
   `.gitignore`, `.env.example` and `.github/workflows/bot.yml`.
   (Or ask Claude to push it once the empty repo exists.)

## 2. Turn on the dashboard
Repo → **Settings → Pages → Source: GitHub Actions**.

## 3. Secrets
Repo → **Settings → Secrets and variables → Actions → New repository secret**:
- `PROPR_API_KEY`: your Propr API key
- `PROPR_ACCOUNT_ID`: the $5K free-trial demo account ID (step 4 shows it)

## 4. First run (dry run, no orders)
1. **Actions** tab → enable workflows → **Agon · Contender Alpha → Run workflow**.
2. Open the run → step **List Propr accounts**: it shows your accounts. Copy the free-trial account's ID into the
   `PROPR_ACCOUNT_ID` secret.
3. That log is public and lists all your Propr account IDs: delete the run afterwards (run page → ⋯ → Delete workflow run).
4. Run the workflow again. The dashboard appears at `https://andys0n.github.io/agon/`.

## 5. Go live on the demo account
After 2-3 days of clean dry runs: edit `.github/workflows/bot.yml`, change `BOT_MODE: dry` to `BOT_MODE: live`, commit.
`PROPR_API_URL` stays on the beta (demo) address. Changing it to `https://api.propr.xyz/v1` points the bot at real
evals. Don't do that until the demo results justify it.

## What the dashboard shows
- Balance, today's and all-time P&L (from hourly equity snapshots)
- Performance from Propr's own closed-trade data: net P&L after fees, win rate, profit factor, avg R, max drawdown
- Equity chart with entries/exits, start, target, bot stop and Propr limit
- Drawdown limits: today's loss vs the bot's −2% stop and Propr's −3% limit, total loss vs −4% / −5%, target progress
- Daily P&L bars, open positions with live unrealized P&L, full trade table (filter per coin), bot activity log

## Good to know
- **Late runs:** GitHub can start a run 5-30 minutes late or skip one. Stops sit on Propr, so this only delays exits on opposite crosses.
- **Failures:** if a run fails, GitHub emails you.
- **Inactive public repos:** GitHub pauses scheduled workflows after 60 days without activity. The bot commits every hour, which should count, but if GitHub ever emails you that the workflow was disabled, re-enable it in the Actions tab.
- **Settings are frozen** in `bot.yml`. Every change shows up in the commit history, which keeps the test honest.
- **Don't trade the demo account by hand.** The bot can't tell your trades from its own.
- **Restart after a halt:** delete `state.json` in the repo. Only do this deliberately.
- **R multiple:** needs the bot's stop level from `journal.csv`. Trades the bot didn't log show "–".
