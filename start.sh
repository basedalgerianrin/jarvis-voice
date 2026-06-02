#!/bin/bash
# JARVIS Voice — Start script
#
# Usage:
#   1. Start Claude Code in a tmux session named "claude":
#        tmux new -s claude
#        claude
#   2. In another terminal, run this script:
#        ./start.sh

set -e

cd "$(dirname "$0")"

# Check for .env
if [ ! -f .env ]; then
    echo "ERROR: No .env file found."
    echo "Copy .env.example to .env and add your API keys:"
    echo "  cp .env.example .env"
    exit 1
fi

# Check tmux session exists
if ! tmux has-session -t claude 2>/dev/null; then
    echo "ERROR: No tmux session named 'claude' found."
    echo ""
    echo "Start Claude Code in tmux first:"
    echo "  tmux new -s claude"
    echo "  claude"
    echo ""
    echo "Then run this script in a separate terminal."
    exit 1
fi

# Install deps if needed
if [ ! -d "venv" ]; then
    echo "Setting up virtual environment..."
    python3 -m venv venv
    source venv/bin/activate
    pip install -r requirements.txt
else
    source venv/bin/activate
fi

echo ""
echo "╔══════════════════════════════════════════╗"
echo "║          JARVIS Voice Server             ║"
echo "╠══════════════════════════════════════════╣"
echo "║                                          ║"
echo "║  Local:  https://localhost:8888            ║"
echo "║  Phone:  https://<your-tailscale-ip>:8888║"
echo "║                                          ║"
echo "║  Open on your iPhone to start talking.   ║"
echo "║  Add to Home Screen for app experience.  ║"
echo "║                                          ║"
echo "╚══════════════════════════════════════════╝"
echo ""

python server.py
