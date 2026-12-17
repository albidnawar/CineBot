# CineBot - Star Cineplex seat alert bot

A personal helper for getting tickets to a busy movie at Star Cineplex (Bangladesh). It watches the
cinema's website, tells you on Telegram the moment shows with free seats appear, rings a loud alarm,
opens the seat page for you and suggests the best seats. **You** pass the site's security check and tap
the seats; the bot does not bypass it and does not pay for anything.

Not affiliated with Star Cineplex. Personal use only, at your own risk. Respect the site's terms.

## What it does
- Watches one movie across the dates and branches you choose (one request per check, every 5 s or slower).
- Telegram alert with one button per date and branch; countdown reminders; health alerts if the site or your internet is down.
- **Ready to book:** when seats appear at your first-choice branch it rings a loud alarm (laptop), opens the seat page
  in your browser (plus backup tabs for other halls that still have your group's seats) and sends the best seats to Telegram.
  Seat choice: cheapest category first, your preferred row, seats together, never leaving a single seat in that row.
- If the site ever drops its human check, it can also place the 2-minute hold itself (needs your saved login).
- Network graph in the portal (internet / DNS / cinema site / Telegram up-down history for 24 hours).
- Survives hiccups: retries, Telegram message queue, auto-restart (`run_forever.py`), keeps Windows awake while watching,
  remembers your search after a restart.

## Set up (Windows)
1. Install Python 3.11+ from python.org (tick "Add python.exe to PATH").
2. Double-click **Start Cineplex Bot.bat**. The first run installs the needed packages and opens the portal
   at http://127.0.0.1:8765 (it only listens on your own computer).
   (By hand: `pip install -r requirements.txt`, `python -m playwright install chromium`, `python app.py`.)
3. In the portal: pick the movie, dates, branches, how many seats, your first-choice branch and time window, then Start.
4. Telegram: make a bot with @BotFather, paste its token in the portal, send your bot a message, pick your chat, Save.
   Use "Send test message" to check it.
5. Optional, only for automatic holds: double-click **Cineplex Login.bat** and log in yourself in the window that opens.
   The bot never sees or stores your password or OTP, only the saved browser session.

Run only one copy per Telegram bot token. Close the bot's window to stop it.

## Notes
- The site currently asks every visitor to pass a Cloudflare Turnstile check before a hold, so "ready to book" is the
  normal path: alarm, seat page, suggestions, you tap.
- Alert times and the launch-time field use Dhaka time. The cinema publishes shows only about 2 days ahead.
- Payment (bKash etc.) is always done by you.

## Private files (never share or commit)
`auth_state.json` (your login session), `secrets.json` (Telegram token), `settings.json` (your search and chat id),
and the `chrome-profile` folder. They are listed in `.gitignore`.

## Files
`app.py` portal + bot, `cineplex.py` site API and seat picking, `hold.py` browser/login helper, `alarm.py`,
`netmon.py` network graph data, `run_forever.py` auto-restart, `keep_awake.py`, `screen.py`, `watch.py` (stand-alone command-line watcher for one show, notifies via ntfy.sh),
`ui.html` the portal page.
