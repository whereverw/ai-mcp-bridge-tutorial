# Third-party notices

This repository contains the tutorial and the 3-tool **adapter bridge** (`bridge_template/server.py`) only.
It does **not** vendor or redistribute the source code of the DSH-side bridge plugins. Those are installed
separately by the reader and remain under their own licenses.

## DeepSeek Harness (DSH)

The desktop application that runs the local agent sessions. See the official DSH distribution for its
license and terms.

## DSH MCP bridge plugins

- [`google-q-dot/dsh-mcp-bridge`](https://github.com/google-q-dot/dsh-mcp-bridge) — original, heavier
  bridge (`dsh-mcp-bridge-server`, 27 `dsh_*` tools). **MIT License**, Copyright (c) 2026 MCP bridge contributors.
- [`weilai5201314/dsh-mcp-bridge`](https://github.com/weilai5201314/dsh-mcp-bridge) — the lighter
  0.4-compatible fork used in this tutorial's tested setup (`dsh_run` / `dsh_status`, loopback `/dispatch`).
  **MIT License**, Copyright (c) 2026 weilai5201314.

Both LICENSE files are available in the respective repositories. If you copy or modify their code,
keep their copyright and permission notices as required by the MIT License.

## Python dependencies

- [`mcp`](https://pypi.org/project/mcp/) — MCP Python SDK (installed from `bridge_template/requirements.txt`)
- [`pydantic`](https://pypi.org/project/pydantic/)

They are listed as dependencies only, not bundled in this repository; each follows its own license.
