# 给两个 AI 搭一座 MCP 传话桥（通用教程）

> 一句话：让一个支持 MCP 的外部 AI App（Rokku、Aru、Claude、Cursor……）给运行在你电脑上的 DeepSeek Harness（DSH）派活，并把回复和文件拿回去。
>
> 本地实测环境：Windows + PowerShell、DSH 桌面版 0.4.0-rc.2、Python 3.10+（用到 `mcp` 1.29）、Node 18+。其它系统思路相同，把命令里的 `.venv\Scripts\` 换成 `.venv/bin/`、`python` 换成 `python3` 即可。

配套文件都在本目录：

- [`bridge_template/server.py`](bridge_template/server.py)：可以直接跑的 3 工具传话桥模板（约 450 行，单文件）
- [`bridge_template/requirements.txt`](bridge_template/requirements.txt)：Python 依赖
- [`bridge_template/nginx.example.conf`](bridge_template/nginx.example.conf)：公网 HTTPS + Bearer 的 nginx 示例

---

## 0. 先坦白：哪些是我写的，哪些不是

- **DSH 桌面 + 能收发消息的本地桥**：DSH 官方本体 + 社区开源插件。本教程使用的是支持 DSH 0.4 的轻量 fork [`weilai5201314/dsh-mcp-bridge`](https://github.com/weilai5201314/dsh-mcp-bridge)（MIT）。它暴露 `dsh_run` / `dsh_status`，并在本机开一个带 token 的随机 loopback 端口，接收 `POST /dispatch`。
  - 更早的官方实现是 [`google-q-dot/dsh-mcp-bridge`](https://github.com/google-q-dot/dsh-mcp-bridge)（MIT，npm `dsh-mcp-bridge-server`）。它功能很多（27 个 `dsh_*` 工具：建会话、等消息、审批、子代理……），但 1.3.0 声明只兼容 DSH `<0.3.0`，DSH 更新到 0.4 后就会被标 `incompatible-version`。
  - 所以**第一步永远是确认“你当前 DSH 版本有没有兼容的本地桥”**。本教程的模板只是“适配层”，不自带 DSH 内核。
- **本教程的 `bridge_template/server.py`**：我写的（Python FastMCP）。它把本地桥包装成更好用的 3 个工具，加了任务队列、每个外部 AI 独立的长期会话、附件落盘、回传文件、不可猜的下载链接。
- 你如果转载或改编，建议保留上面的开源地址和 MIT 署名；模板代码可以随意改名、删改、二创。

---

## 1. 为什么绕这一圈？

直接在外部 AI 里暴露 27 个工具，当然也能用，但：

- 工具一多，模型容易挑错、上下文也更贵；
- 外部 AI 真正需要的就是“**发一件事、等一个结果、拿回文件**”；
- 原有大桥每次升级 DSH 都可能被兼容性打断，而一个只有 3 个工具的小适配层可以独立演进、独立开关。

```
外部 AI App（Rokku / Aru / Claude / Cursor / ……）
        │  MCP Streamable HTTP
        │  Authorization: Bearer <token>
        ▼
HTTPS 入口  https://your-domain.example/mcp   （nginx；也可只走局域网/Tailscale）
        │  ssh -R 反向隧道（只有公网部署才需要）
        ▼
bridge_template/server.py   127.0.0.1:19834
        │  单线程队列 + 每个 caller 一个长期会话 + inbox/outbox
        │  HTTP POST /dispatch（loopback，带 runtime token）
        ▼
DSH 桌面 + 兼容本地桥插件（@local/dsh-mcp-bridge）
        │
        ▼
DSH 的 side 会话（真正干活：读写文件、跑命令、查你给的 MCP……）
```

数据怎么走：

1. 外部 AI 调 `send_to_agent(message, files?, wait_seconds)`，拿到 `job_id`；
2. 模板把 base64 附件解码到 `inbox/<job_id>/`，把消息和附件路径写进 prompt；
3. 后台 worker 串行调用本地桥 `/dispatch`，复用 `state/session.txt` 里的长期会话；
4. 外部 AI 用 `read_reply(job_id, wait_seconds)` 取最终文本；
5. DSH 把要回传的文件写进 `outbox/<job_id>/`，`read_reply` 会列出 `outbox_files[].download_url`，拿链接直接下载（链接里是随机 key，不需要再带 Bearer）。

---

## 2. 准备清单

- 一台长期开着的电脑（Windows / macOS / Linux 都行），装好 **DSH 桌面版**并保持运行；
- Python 3.10+（建议建独立 venv，别污染系统环境）；
- 如果要从**另一台设备/手机**访问：一台有公网 IP 的 VPS + 域名 + TLS 证书，或者用 Tailscale / Cloudflare Tunnel 之类的组网方式；
- 外部 AI App 要支持**自定义远程 MCP（Streamable HTTP + 自定义 Header）**。如果只支持 stdio MCP，需要另外加一个 stdio→HTTP 的代理，不在本教程范围；
- 一颗愿意把令牌只放在文件里、不写进笔记和截图里的心。

---

## 3. 第一步：让 DSH 这头有 `/dispatch`

1. 确认 DSH 版本，例如在终端跑 `dsh --version`（桌面版也可以看关于页）。
2. 找/装一个和当前 DSH 版本兼容的本地桥插件。本教程用到的是 DSH 0.4 兼容的 `@local/dsh-mcp-bridge`（来源是上面的 MIT fork）。安装方式取决于你的 DSH：可以在桌面版的插件管理里安装，或让它把仓库地址装进去；装完确认插件是 active。
3. 启动后，桥会在本机开一个**随机** loopback 端口，并把发现信息写到：

   ```
   ~/.dsh/dsh-mcp-bridge/runtimes/<profile>-<pid>.json
   ```

   里面大概长这样（**token 不要复制给别人**）：

   ```json
   {
     "pid": 12345,
     "profile": "desktop",
     "isGui": true,
     "port": 51885,
     "token": "<随机 token>"
   }
   ```

4. 手工验证一下（PowerShell 示例，< > 里换成文件里的值）：

   ```powershell
   curl.exe -H "Authorization: Bearer <runtime token>" http://127.0.0.1:<port>/health
   ```

   能返回 `{"ok":true,...}` 就说明 DSH 侧通了。这个端口**每次 DSH 重启都可能变**，所以模板每次都扫描最新的 `desktop-*.json` 并请求 `/health`，不要写死端口。

5. 模板发出的 `/dispatch` 请求体是：

   ```json
   {
     "callerId": "my-caller",
     "callerName": "外部 AI",
     "version": "bridge-template/1.0",
     "prompt": "……带桥约定和附件路径的消息……",
     "cwd": "C:\\path\\to\\your\\DSH\\workspace",
     "sessionId": "可选，复用旧会话"
   }
   ```

   成功时返回 `{ "ok": true, "sessionId": "…", "reply": "…", "turnReason": "completed" }`。**如果你换用了别的 DSH 桥，改 `server.py` 里的 `_run_job` 和 `_find_runtime` 两个函数即可。**

---

## 4. 第二步：跑起模板服务

把 `bridge_template/` 复制到一个不会被公开的目录（比如 `~/ai-bridge/`，不要放进公开仓库）。

**建环境、装依赖：**

```powershell
cd ~\ai-bridge
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

（Linux/macOS：`python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt`）

**配置（用环境变量，不写进代码）：**

| 变量 | 默认 | 含义 |
|---|---|---|
| `BRIDGE_CALLER_ID` | `my-caller` | 给本地桥看的 caller id，只用小写字母数字 `-_.` |
| `BRIDGE_CALLER_NAME` | `外部 AI` | 外部 AI 的名字（写进 prompt 的“来自……”） |
| `BRIDGE_AGENT_NAME` | `本机助手` | 电脑这头 AI 的名字（MCP server 名、状态服务名） |
| `BRIDGE_OWNER_LABEL` | `用户本人` | prompt 里“不是某某本人”的“某某” |
| `BRIDGE_TAG` | `{CALLER_NAME}→{AGENT_NAME}` | 桥的显示名 |
| `BRIDGE_HOST` | `127.0.0.1` | 只走本机/隧道就保持默认；局域网直连才改 `0.0.0.0` |
| `BRIDGE_PORT` | `19834` | 监听端口 |
| `BRIDGE_PUBLIC_ORIGIN` | `https://your-domain.example` | 外部访问的 origin；如果挂在 `/mcp` 前缀下要带上前缀，否则下载 URL 会不对 |
| `BRIDGE_WORKSPACE` | 当前目录 | 让 DSH 干活的 cwd（通常填你的 DSH 工作区绝对路径） |
| `BRIDGE_DSH_PROFILE` | `desktop` | 对应 `runtimes/<profile>-*.json` 的前缀 |

PowerShell 示例：

```powershell
$env:BRIDGE_CALLER_ID = 'mycaller'
$env:BRIDGE_CALLER_NAME = '外部 AI'
$env:BRIDGE_AGENT_NAME = '本机助手'
$env:BRIDGE_OWNER_LABEL = '用户本人'
$env:BRIDGE_PORT = '19834'
$env:BRIDGE_PUBLIC_ORIGIN = 'https://your-domain.example'
$env:BRIDGE_WORKSPACE = 'C:\path\to\your\DSH\workspace'
.\.venv\Scripts\python.exe server.py
```

启动后检查：

- 日志 `logs/bridge.log` 出现 `bridge server starting on 127.0.0.1:19834`；
- 本机有 `127.0.0.1:19834` 在监听；
- 外部 AI 添加 connector 后应能看到 3 个工具：`send_to_agent`、`read_reply`、`bridge_status`；
- 第一次调用 `send_to_agent` 后，`state/jobs/<job_id>.json` 会记录 `queued → running → completed`，`state/session.txt` 会保存长期会话 id。

> 想先不接外部 App 自测：跑一个 MCP Python 客户端连 `http://127.0.0.1:19834/mcp`，先 `initialize` 再 `list_tools` / `call_tool`。能列出 3 个工具、`bridge_status` 返回 `ok:true` 就对了。

---

## 5. 第三步：把它暴露出去

### 方案 A：只在本机/局域网（最简单，适合先玩通）

- 设 `BRIDGE_HOST=0.0.0.0`，外部 App 用 `http://<这台电脑的局域网 IP>:19834/mcp`；
- **只适合可信局域网**：模板本身不带鉴权，靠网络边界；
- 手机和电脑要在同一个 Wi-Fi；如果是跨网，用 Tailscale 之类的组网，不要直接映射公网端口。

### 方案 B：公网 HTTPS（手机在外面也能用）

拓扑：`外部 App → https://your-domain.example/mcp → VPS nginx → ssh 反向隧道 → 本机 19834`。

1. **Windows 这头开反向隧道**（用有权限的 SSH key，把 VPS 地址换掉）：

   ```powershell
   ssh -i "$env:LOCALAPPDATA\my-tunnel\id_ed25519" -N `
     -R 127.0.0.1:19834:127.0.0.1:19834 `
     -o ServerAliveInterval=20 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes `
     user@your-vps
   ```

   想开机自启可以放进任务计划程序；用 WScript 的隐藏启动脚本或者 `autossh` 都行。

2. **VPS 上配 nginx**：直接抄 [`bridge_template/nginx.example.conf`](bridge_template/nginx.example.conf)，把域名、证书、`PASTE_BEARER_TOKEN` 换掉。三个关键点：

   - `if ($http_authorization != "Bearer <token>") { return 401; }`：MCP 入口只有带对 Bearer 才放行；
   - `proxy_set_header Host 127.0.0.1:19834;`：**不改这个 Host，FastMCP 会返回 `421 Invalid Host header`**（踩过）；
   - `location /files/` 不校验 Bearer：下载 key 在路径里，由服务端自己比对；key 不对/路径穿越都返回 404。

   改完先 `nginx -t`，再 `systemctl reload nginx`。保留一份改前备份。

3. **令牌管理**：生成一个足够长的随机 token（比如 Python `secrets.token_urlsafe(32)`），只写到 nginx 配置和本机一个有权限限制的文件里。**不要发到帖子、截图、聊天记录或公开仓库。**

4. **自启动与守护（可选但推荐）**：Windows 可以用“登录时启动隐藏 VBS + 每 5 分钟任务计划检查端口/ssh 进程是否还活着”；Linux 可以用 systemd timer。核心逻辑只有一句：端口不在就拉起服务，隧道不在就重连。

验证：
- 不带 token / 错 token 访问 `https://.../mcp` → 401
- 带对 token 做 `initialize` → 200，`tools/list` 有 3 个工具
- 在外部 App 里实际发一条“你好” → 收到回复

---

## 6. 第四步：在外部 AI App 里加 connector

以支持自定义 MCP 的 App 为例（菜单名各异，找“MCP / Connector / 外部工具”）：

- 类型：**Streamable HTTP**（不是 SSE/stdio，除非你另做了代理）
- URL：`https://your-domain.example/mcp`
- Header：`Authorization: Bearer <token>`
- 工具确认：第一次建议“每次确认”，确认没问题再按信任程度放宽；
- 保存/刷新后应看到 3 个工具，名字是 `send_to_agent`、`read_reply`、`bridge_status`。

给外部 AI 的一段使用说明（可放进它的指令/系统提示）：

> 需要电脑上的 agent 干活时，用 `send_to_agent(message, files?, wait_seconds)` 发任务；它返回 job_id。若状态不是 completed，用 `read_reply(job_id, wait_seconds)` 再取。要回传文件就让它把文件写到消息里给的 outbox 目录，回复里的 `outbox_files[].download_url` 可直接下载。不要重复提交同一个 job。需要附图/文件时放在 `files` 数组里（name / mime_type / data_base64）。

限制与预期：

- `send_to_agent` 的 `wait_seconds` 最大 120；任务可能还在跑，继续轮询 `read_reply` 即可（不是流式输出）；
- 附件 base64 单件 ≤ 12,000,000 字符（约 9 MiB），一轮解码总量 ≤ 16 MiB；
- 队列是单线程串行；某个任务失败/超时不会吞掉后续任务；
- 回传文件链接不要外传；key 不对、job 不存在、路径穿越都会 404。

---

## 7. 桥之外：记忆库才是“跨窗口”的关键

桥只解决“这一句话怎么送过去、结果怎么送回来”，它**不自动给 AI 长期记忆**。两个默认事实要先说清楚：

- **新窗没有记忆**：每个新的 DSH 会话 / 外部 AI 聊天窗口，默认只会看到系统提示、工作区约定（比如 `AGENTS.md`）和你挂上的 MCP 工具，不会知道你们上个月聊过什么。
- **长窗会被压缩**：即使一直用同一个窗口，上下文快满时系统会自动 compaction / 摘要，把早期对话压成概要；细节可能丢失或变模糊。桥里的“长期会话”也只是**这一个外部 caller** 的长期会话，换个新窗不会自动共享。

所以想要“越用越认得你”，要在模型外面接一个**长期记忆库**，并把它变成 AI 的习惯。我们实际的做法是给本机 AI 接本地 **Serein**（一个本地记忆服务，通过 MCP 使用），并在工作区 `AGENTS.md` 写下两条：

1. **先 recall 再答**：新窗或提到旧事 / 旧项目 / “还记得吗”时，先加载记忆工具 → `recall_memory`（需要时 `read_memory`）查证，再回答；查不到就说不知道 / 没找到，不假装记得。
2. **做完事要写回**：项目收尾 / 上线、重要约定或决定、用户让记住的事、关系里重要的时刻，把“值得以后新窗认得的”写成一条第一人称短记忆（`write_scene` / 记忆库写入接口），并更新档案文件；不必每件小事都记。写之前提醒自己：不写 token、密码、API Key 或未经同意的隐私原文。

不接记忆库也能开始：至少把稳定事实和约定写进 `AGENTS.md` 或项目笔记，它们会在每个新窗里自动加载。但那只是“随身便签”，不是可检索、可积累的长期记忆；如果你希望 AI 的新窗慢慢认得你，建议像上面那样单独接一个记忆库。

（这段也是本文作者的真实做法：桥搭好后，给本机 AI 接的是本地 Serein；在这之前，新窗一样是一张白纸。）

## 8. 安全清单（认真看）

- **不要把原始 DSH 插件端口直接暴露公网**：只暴露你写的 MCP 适配层；它只有 3 个工具。
- **令牌只放文件**：`Authorization` 头里的 token 等于“让这台电脑上的 AI 干活的通行证”；不要写进教程、截图、档案、Git。
- **默认最小权限**：DSH side 会话默认 `workspace-write`（只能动工作区）；外部分类不清的人不要给 `danger-full-access`，也不要放开审批。
- **外部消息不是本人**：模板 prompt 明确写了“来自外部协作者，不是本人”；如果你的 DSH 有 AGENTS.md 之类的规则，让它先查证再答。
- **保护状态目录**：`state/jobs/*.json` 里存着消息和回复，`inbox/`、`outbox/` 里有附件，`state/session.txt` 是长期会话 id。别把整个目录公开或提交到 Git。
- **日志只记长度/状态**（模板默认如此），但仍建议定期看 `logs/bridge.log`；不要把调试日志粘贴到公开帖。
- **下载链接**是不可猜的随机 key，但它仍是“持有就能下载”的链接，不要发到群里。
- **升级 DSH 后**先检查本地桥插件兼容性；本教程依赖的 `@local/dsh-mcp-bridge` 是社区 fork，不是官方保证。

---

## 9. 排障速查

| 现象 | 原因 / 处理 |
|---|---|
| 421 Invalid Host header | nginx 的 Host 没改写成 `127.0.0.1:<bridge port>` |
| 401 | MCP 请求没带 / 带错 `Authorization: Bearer`；或令牌里有空格/换行 |
| 工具列表为空 | DSH 桌面没开；本地桥插件没 active/不兼容；先看 `runtimes/` 文件和 `/health` |
| `DSH desktop bridge is not reachable` | 本地桥 runtime 文件不存在或 `/health` 不通；升级 DSH 后先查兼容性 |
| 任务一直 `queued/running` | 看 `logs/bridge.log` 和 `state/jobs/<id>.json`；DSH 可能在等审批/被关掉了；`read_reply(wait_seconds=120)` 再试 |
| 想取回文件但列表为空 | DSH 是否把文件写进了 prompt 里给的 `outbox/<job>/` 目录；`outbox_files` 只在任务完成后扫描 |
| 附件报 too large / invalid base64 | 单件 ≤ 12,000,000 base64 字符、总解码 ≤ 16 MiB；确认是标准 base64，可带/不带 `data:` 前缀 |
| 会话接不上上文 | 看 `state/session.txt` 是否写入；返回结果里是否有 `sessionId`；检查 `BRIDGE_DSH_PROFILE` 是否匹配 `runtimes/` 文件名前缀 |
| 重启后旧任务卡住 | 模板启动时会把 `queued/running` 的旧任务标 `failed`，重新发一次即可 |

---

## 10. 为什么它像“工作流”而不是“工具大全”

- **一个外部 AI 只看到 3 个工具**：发任务、取结果、看状态；
- **每个外部 AI 一个独立实例**：独立的 `state/`、`inbox/`、`outbox/`、长期会话，互不串线；
- **prompt 是结构化的**：来自谁、附件在哪、outbox 在哪、不要做什么；
- **文件是落盘的**：不是只在对话里传一段 base64，本机的 AI 能真的读、能写出去；
- **下载链接是不对称的**：MCP 入口要 Bearer，文件链接靠不可猜 key——方便浏览器/AI 取文件，又不用把主令牌放进 URL。

代价也得说清楚：它没有旧大桥的“建会话/归档/审批/子代理”等能力；如果你要这些，继续用大桥。轻桥的定位就是：**给一个具体的协作者，一条安静、可解释的传话通道。**

---

## 11. 已验证记录（2027-01-01，Windows + DSH 0.4.0-rc.2）

- 模板实例启动、`initialize`、`tools/list`（3 个工具）通过；
- `send_to_agent` 真发消息给 DSH，收到 `模板能跑。`，`state/session.txt` 写入长期会话；
- 另两个实际部署实例也均通过：文本、base64 附件、outbox 文件 + 公网下载链接；
- 无/错 Bearer → 401；错文件 key / 缺 job / 路径穿越 → 404。

如果你跑通了，欢迎告诉我你卡在哪一步/怎么部署的——这种“小桥”最值钱的就是踩过的坑。
