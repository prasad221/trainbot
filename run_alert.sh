#!/usr/bin/env bash
#
# Train Alert Runner Script
# Usage:
#   ./run_alert.sh test      -> Test Telegram connection
#   ./run_alert.sh once      -> Run 1 availability check
#   ./run_alert.sh start     -> Run continuously in background (daemon)
#   ./run_alert.sh stop      -> Stop background daemon
#   ./run_alert.sh status    -> Check if daemon is running
#   ./run_alert.sh logs      -> View live logs
#

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
PID_FILE="$DIR/train_alert.pid"
LOG_FILE="$DIR/train_alert.log"

case "$1" in
    test)
        echo "Testing Telegram Bot..."
        python3 "$DIR/train_alert.py" --test
        ;;
    once)
        echo "Running single availability scan..."
        python3 "$DIR/train_alert.py" --once
        ;;
    start)
        if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
            echo "⚠️ Train alert is already running with PID $(cat "$PID_FILE")"
            exit 0
        fi
        echo "🚀 Starting Train Alert daemon in background..."
        nohup python3 -u "$DIR/train_alert.py" --daemon >> "$LOG_FILE" 2>&1 &
        echo $! > "$PID_FILE"
        echo "✅ Started with PID $(cat "$PID_FILE"). Logs at: $LOG_FILE"
        ;;
    stop)
        if [ -f "$PID_FILE" ]; then
            PID="$(cat "$PID_FILE")"
            if kill -0 "$PID" 2>/dev/null; then
                kill "$PID"
                echo "🛑 Stopped Train Alert daemon (PID $PID)."
            else
                echo "⚠️ Process $PID is not running."
            fi
            rm -f "$PID_FILE"
        else
            echo "⚠️ No PID file found."
        fi
        ;;
    status)
        if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
            echo "🟢 Running (PID: $(cat "$PID_FILE"))"
        else
            echo "🔴 Not running"
        fi
        ;;
    logs)
        tail -f "$LOG_FILE"
        ;;
    *)
        echo "Usage: $0 {test|once|start|stop|status|logs}"
        exit 1
        ;;
esac
