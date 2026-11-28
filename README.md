# TrainBot

A Telegram bot that checks IRCTC seat availability for a route you send it, and alerts you when seats or RAC open up.

## Usage
Send a message in any order, case-insensitive:

```
SC TUNI 30-12-2026
SC TUNI 12740 30-12-2026 3A
SC TUNI 12740 30-12-2026 tatkal
```
Defaults: classes SL, 3A, 2A; quota General.

## Setup
```bash
cp config.example.json config.json   # add your Telegram bot token and chat ID
export IRCTC_API_KEY=...             # availability API key
python3 bot.py
```
`run_alert.sh` starts, stops, and tests the bot. See `deploy/DEPLOY.md` for running it as a systemd service.

## Notes
- Concurrent availability checks with a thread pool
- Watches re-check on a schedule and notify only when status changes
