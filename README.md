# Klokast AI runner setup

The files of the AI runner image (`<box>-air`) that do not need the Klokast
base: the shell profile, the tmux settings, the MOTD, the Codex update setting
and the workspace helper with its modules. They run only in the runner.

`air.json` lists each file: its path in the image, its source in this
repository and its mode. The Klokast base refuses a target outside its allowed
paths, so this repository cannot place sudoers, doas, SSH, OpenRC or Tailscale
files.

The Instance of a Klokast deployment pins one commit of this repository
(`airunner-source`). The operator changes the pin with `kk air source`; a push
here selects nothing. See `doc/airunner.md#runner-source` in klokast-box.

Tests: `python3 -m unittest discover -s tests`.
Agents run them inside a tmux pane of their own runner. Thus each test module
that imports workspace code first imports `tests/live_tmux_guard.py`. Before you
remove a refusal in that code, run its tests with a fake `tmux` and a fake
`os.kill`: a test that continues past it can stop the session of the agent.
