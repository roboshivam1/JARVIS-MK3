# The plan lane: Claude Code on the server

Heavy work - research, writing, code when the Mac is away, and HUD scenes -
runs through Claude Code on your Claude plan instead of the API. The
runner is the ordinary worker program, run on the VPS as its own user.

## How work is routed

| work          | first choice            | then                 | last   |
|---------------|-------------------------|----------------------|--------|
| code          | Mac (`claude-code`)     | server (`claude-plan`) | API  |
| research, writing | server              | Mac                  | API    |
| HUD scenes    | server                  | -                    | API    |
| chat, meals, voice, check-ins | API (unchanged)  |              |        |

Every job goes through the budget (`JARVIS_PLAN_BUDGET_PCT`, default 70):

- under it: Claude Code;
- past it: you get ONE Telegram question per window (Yes / No, 15 minutes).
  Background work waits for the answer; a HUD scene goes to the API at once.
- Yes: Claude Code until that window resets. No, or no answer: the waiting
  work is redone on the API, and new work uses the API until the reset.
- Plan out of usage (100%): the API until it resets, no question.

Ask JARVIS "how much Claude have you used?" for the current reading.

## One-time setup

[mac] make the plan token (opens a browser, prints a token valid for a year):

    claude setup-token

[vps] the runner user, its sandbox tools, and Claude Code:

    sudo adduser --system --group --home /home/claude-runner --shell /bin/bash claude-runner
    sudo apt-get install -y bubblewrap socat
    sudo -u claude-runner -H bash -c 'curl -fsSL https://claude.ai/install.sh | bash'
    sudo -u claude-runner -H /home/claude-runner/.local/bin/claude --version
    sudo -u claude-runner bwrap --ro-bind / / true && echo "sandbox ok"

If the last line fails, the server blocks the sandbox and every run will be
refused (by design) - tell JARVIS's builder before going further.

[vps] lock the Core's secrets to the Core:

    sudo chmod 600 /opt/jarvis/app/.env
    sudo chmod 700 /opt/jarvis/data

[vps] one new secret for the Core, the same value for the runner:

    RUNNER_TOKEN=$(openssl rand -hex 32)
    echo "JARVIS_RUNNER_TOKEN=$RUNNER_TOKEN" | sudo tee -a /opt/jarvis/app/.env > /dev/null
    sudo mkdir -p /etc/jarvis
    echo "JARVIS_WORKER_TOKEN=$RUNNER_TOKEN" | sudo tee /etc/jarvis/runner.env > /dev/null
    sudo nano /etc/jarvis/runner.env

Add the plan token from the Mac as a second line, then save:

    CLAUDE_CODE_OAUTH_TOKEN=<the token>

If the Core listens somewhere other than 127.0.0.1 (check with
`sudo grep GATEWAY_HOST /opt/jarvis/app/.env`), add a third line:

    JARVIS_CORE_URL=ws://<that address>:8321/ws/worker

Then:

    sudo chmod 600 /etc/jarvis/runner.env
    sudo chown root:root /etc/jarvis/runner.env

[vps] install and start:

    cd /opt/jarvis/app
    uv sync --locked --extra voice --extra worker
    sudo cp deploy/systemd/jarvis-runner.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl restart jarvis-core
    sudo systemctl enable --now jarvis-runner
    journalctl -u jarvis-runner -n 30 --no-pager

Look for "claude code jobs registered" and the worker connecting.

## Redeploying later

    cd /opt/jarvis/app && git pull
    uv sync --locked --extra voice --extra worker
    sudo systemctl restart jarvis-core jarvis-runner

## What the runner can and cannot do

- Its token opens the worker socket and nothing else, and the Core gives
  it the single capability `claude-plan` whatever it claims.
- It cannot read the Core's `.env` or database (systemd hides them).
- Claude Code's shell runs in its sandbox (bubblewrap): writes only in
  the run folder, network only to the Python package index. A run with
  no working sandbox is refused, not run unguarded.
- HUD scenes get four tools (guide, peek, show, save) and no shell or
  files. Each job's HUD token works only while that job runs.
- Money and health reach it only as the HUD's summaries, never rows.
- The plan token is for inference only: no claude.ai artifacts from here.
