# Use the hub from an AI client (MCP)

The hub comes with a small program, `hdmi-hub-mcp`, that lets an AI client such as Claude read your matrices and
run your scenes. The AI client starts it on your computer. It talks to the hub only, and never to a matrix.

It works with [multi-matrix control](../api/MULTI_MATRIX_API_V1.md), so the hub needs `MULTI_MATRIX_ENABLED=true`.

## What it can and cannot do

| It can | It cannot |
| --- | --- |
| Show matrices, what their outputs show, ports, cables and rules | Show the address of a matrix or a login |
| Show, preview, create, change and delete scenes | Change the setup, cables, rules or logins |
| Run a scene, follow the run and cancel it | Run a scene without the digest of its preview |
| Show buttons, schedules, their next time and their history | Create or change buttons and schedules |
| Press a button that you set up | Release a blocked output. Only a person can, in the hub |

- **The preview comes first.** A run or a press needs the digest of a preview. If something that matters changed since,
  the hub refuses. The digest proves that there was a preview, not that you agreed to it. So let your client ask you
  before it uses `run_scene`, `press_button`, `update_scene` and `delete_scene`. The program marks which tools only
  read and which change something, and most clients use that to decide when to ask.
- **Only "done" is done.** That means that every step is confirmed. "Unknown" means that a command may or may not have
  worked, or may still arrive. The hub does not try again by itself and blocks that output. Release it in the hub only
  after you made sure that the command cannot arrive any more, for example by switching the matrix off and on. What the
  screen shows is no proof.
- **If you stop a call to `run_scene`,** the hub is asked to stop that run too. Steps that are done stay done.
  Stopping a call to `press_button` does not stop its run.

## Install

You need Python 3.12 or newer and the source of the hub on the computer with the AI client. The hub itself may run
on another computer. In the folder of the hub:

```powershell
# Windows
python -m venv .venv
.venv\Scripts\python -m pip install ".[mcp]"
```

```bash
# macOS and Linux
python3 -m venv .venv
.venv/bin/python -m pip install ".[mcp]"
```

The program is then `.venv\Scripts\hdmi-hub-mcp.exe` or `.venv/bin/hdmi-hub-mcp`. Use its full path below. After an
update of the hub, run the last command again.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `HUB_URL` | `http://127.0.0.1:8080` | The address of the hub, without a path |
| `HUB_API_KEY` | none | An API key. Needed when the hub has a control PIN |

Make the key on the hub's page **Settings → Security → API keys**. Give each AI client a key of its own, so that you
can delete it alone. The program sends the key to the hub and never shows or logs it. The configuration file of the
client has it in clear text, so do not share that file or put it into Git. With `http://` the key also crosses your
network in clear text.

### Claude Desktop

Open **Settings → Developer → Edit Config**. The file is `%APPDATA%\Claude\claude_desktop_config.json` on Windows and
`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS.

```json
{
  "mcpServers": {
    "hdmi-hub": {
      "command": "C:\\path\\to\\hub\\.venv\\Scripts\\hdmi-hub-mcp.exe",
      "env": {
        "HUB_URL": "http://127.0.0.1:8080",
        "HUB_API_KEY": "your key"
      }
    }
  }
}
```

Quit Claude Desktop completely and start it again. If the program does not start, `mcp-server-hdmi-hub.log` in
`%APPDATA%\Claude\logs` or `~/Library/Logs/Claude` says why.

### Claude Code

```bash
claude mcp add --env HUB_URL=http://127.0.0.1:8080 --env HUB_API_KEY=your-key --transport stdio hdmi-hub -- /path/to/hub/.venv/bin/hdmi-hub-mcp
```

`claude mcp list` shows whether it is connected, and so does `/mcp` in a session.

### VS Code

Create `.mcp.json` in the folder you open. The key stays in an environment variable, so set `HUB_API_KEY` before you
start VS Code.

```json
{
  "mcpServers": {
    "hdmi-hub": {
      "command": "/path/to/hub/.venv/bin/hdmi-hub-mcp",
      "env": {
        "HUB_URL": "http://127.0.0.1:8080",
        "HUB_API_KEY": "${HUB_API_KEY}"
      }
    }
  }
}
```

Older versions of VS Code read `.vscode/mcp.json` instead, with `servers` in place of `mcpServers`.

## Limit it to one matrix

1. Set a **control PIN** in the hub. Without one the hub is open, and a client that sends no key at all may use every
   matrix. A key that the hub does not know is always refused.
2. Make an API key for this client and note its ID. `GET /api/auth/api-keys` lists the IDs.
3. Add the ID to `clients` in the [setup](../api/MULTI_MATRIX_API_V1.md#setup), with the matrix it may use:
   `{"client_id": "0123456789abcdef", "device_ids": ["bk-room"]}`.
4. Put the key into `HUB_API_KEY` and start the AI client again.

This client can then preview and run scenes, cancel its runs and press buttons, all with its own matrices only. It can
never create, change or delete a scene, also when the hub has no admin PIN.

Good to know:

- The client still sees the names, cables and scenes of all matrices, because the hub shows them to everybody.
- The client may press a button only when it may use every matrix of the button's scene. It does not see how a run
  ended that is not its own.

## When something goes wrong

| Message | What to do |
| --- | --- |
| `hub_unreachable` | Start the hub, or correct `HUB_URL` |
| `hub_too_old` | Update the hub, or check that `HUB_URL` is the hub and not another program |
| `not_available` | Set `MULTI_MATRIX_ENABLED=true` and restart the hub. If it is set, read the log of the hub |
| `api_key_required` | The hub has a control PIN. Put an API key into `HUB_API_KEY` |
| `unknown_key` | The hub does not know the key in `HUB_API_KEY`. Copy it again or make a new one |
| `admin_pin_required` | The hub has an admin PIN. Change the scene on its web page. This program never takes a PIN |
| `not_allowed` | The key is limited to some matrices, so it cannot change scenes. Do it on the web page of the hub |
| `address_refused` | Add the host name in `HUB_URL` to `ALLOWED_HOSTS` of the hub, or use its IP address |
| `answer_lost` | Nobody knows yet whether it worked. The message says how to find out without doing it twice |

The program writes one line to its log for each run it asks for, with the key of that run. If the client was closed
before the answer came, `run_scene` with the same scene, digest and key finds that run and sends nothing twice.

## Tested

With the official MCP SDK for Python 2.3.0 on Windows and Python 3.12, against the hub with three simulated matrices.
Protocol versions: 2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25 and 2026-07-28. Only the local connection over stdin
and stdout exists; there is no network port. The three clients above were not tested themselves. Their configuration
follows their documentation of December 2026.
