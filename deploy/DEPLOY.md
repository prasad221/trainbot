# AWS deploy (EC2, Ubuntu 22.04 or 24.04)

A small instance is enough (1 vCPU, 1-2 GB RAM, 8 GB disk). The bot uses only the Python
standard library, so there is nothing to pip install.

## 0. Rotate the secrets first
The Telegram token and the API key were pasted into chats and kept in plain files on the Mac.
Treat them as exposed. In @BotFather send /revoke for the bot to get a new token, and
regenerate the API key on api.irctc.dev. Use the NEW values below.

## 1. Launch the instance
- No inbound ports are needed (the bot only makes outbound calls).
- If you want SSH, allow port 22 from YOUR IP only, or use SSM Session Manager and open nothing.

## 2. Prepare the server (run on the instance)
    sudo apt-get update
    sudo apt-get install -y python3
    sudo useradd --system --home /var/lib/trainbot --shell /usr/sbin/nologin trainbot
    sudo mkdir -p /opt/trainbot /etc/trainbot /var/lib/trainbot
    sudo chown trainbot:trainbot /var/lib/trainbot

## 3. Copy the files (run on your Mac, in ~/train_alert_project)
    scp bot.py train_alert.py config.json deploy/trainbot.service deploy/env.example ubuntu@<EC2-IP>:/tmp/

## 4. Install them (run on the instance)
    sudo mv /tmp/bot.py /tmp/train_alert.py /opt/trainbot/
    sudo mv /tmp/config.json /etc/trainbot/config.json
    sudo mv /tmp/env.example /etc/trainbot/env
    sudo chmod 600 /etc/trainbot/env
    sudo mv /tmp/trainbot.service /etc/systemd/system/
    sudo nano /etc/trainbot/env

In /etc/trainbot/env put the NEW token and key.
In /etc/trainbot/config.json delete the telegram bot_token value (the env var wins anyway)
and the api key_file line.

## 5. Carry over your state (watches, board, credits) so nothing is lost
Run on the Mac:

    scp watches.json board.json api_usage.json learned.json recent.json settings.json ubuntu@<EC2-IP>:/tmp/

Run on the instance:

    sudo mv /tmp/watches.json /tmp/board.json /tmp/api_usage.json /tmp/learned.json /tmp/recent.json /tmp/settings.json /var/lib/trainbot/
    sudo chown trainbot:trainbot /var/lib/trainbot/*

Skip any file you do not have (scp will tell you).

## 6. Stop the Mac copy BEFORE starting the service
Two bots on one Telegram token take messages from each other. On the Mac press Ctrl+C in the
bot terminal (and run ./run_alert.sh stop if the old daemon ran).

## 7. Start it (run on the instance)
    sudo systemctl daemon-reload
    sudo systemctl enable --now trainbot
    sudo journalctl -u trainbot -f

Look for "Connected as @dailyexpensive_bot". Then send /start in Telegram.

## Everyday commands
| What | Command |
|---|---|
| status | systemctl status trainbot |
| restart after changing code | sudo systemctl restart trainbot |
| last 100 log lines | sudo journalctl -u trainbot -n 100 --no-pager |
| back up the state | sudo tar czf trainbot-state.tgz -C /var/lib trainbot |

## Notes
- The unit sets TZ=Asia/Kolkata, so watch dates and the dashboard clock follow India time.
- TLS is verified by default now. The Mac needed it switched off only because of the office proxy.
- If api.irctc.dev answers 403 from the AWS address, some providers block datacenter ranges.
  That is not a bug in the bot; ask the API provider.
- Server cost: check current AWS pricing; a small instance is cheap but not free after the free tier.
