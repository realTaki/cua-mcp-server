# cua-mcp-server

给 Claude（claude.ai 自定义连接器，例如 Claude Duet）的远程 MCP 入口，能在两台 Oracle 上跑命令、读写文件、操作桌面。
全部用现成的开源组件拼起来，本仓库只有配置、systemd 单元和脚本，服务直接从这份检出运行（/srv/cua-mcp-example）。

## 结构

```
claude.ai ──HTTPS──▶ Tailscale Funnel，独立节点 cua（443 入口 / 8443 登录回调）
                        │
                        ▼
              Pomerium 127.0.0.1:18443   ← MCP 的 OAuth 2.1（动态注册/CIMD），上游 GitHub 登录，只放行 example-operator
                        │
                        ▼
              mcp-proxy 127.0.0.1:18600  ← 把 stdio MCP 转成 Streamable HTTP（/mcp）
                        │
                        ▼
              cua daemon mcp（stdio）     ← cua Spaces 客户端，已注册两台：
                 ├─ example-gateway  direct 192.0.2.10:3211
                 └─ example-worker  direct 192.0.2.20:3211
```

两台都跑了 `cua host setup --direct <tailnet IP>:3211 --share desktop`：共享本机桌面、shell、文件，只在 tailnet 上提供，不经 cua.ai 中继、不用 cua.ai 账号、不计远程时长。它装的 `cua-spacesd-host.service`（用户单元）由 cua 自己管理，不在本仓库。

| 组件 | 版本 | 位置 |
|---|---|---|
| cua Spaces（deb） | 0.43.0（cua CLI 0.32.0，cua-spacesd 0.20.0） | /opt/Cua Spaces，CLI 链接 ~/.local/bin/cua |
| mcp-proxy（sparfenyuk） | 0.15.2 | `uv tool`，~/.local/bin/mcp-proxy |
| Pomerium | 0.34.4 | ~/.local/opt/pomerium-0.34.4，链接 ~/.local/bin/pomerium |

systemd 用户单元（已开 linger，全部 enable 开机自启），本仓库 `systemd/` 里，用 `systemctl --user link` 链进去：`cua-mcp-tailscaled`（第二个 tailscaled，用户态，节点名 cua，state 在 ~/.local/state/cua-mcp-server/tailscale，只负责公网入口）、`cua-mcp-daemon` → `cua-mcp-proxy` → `cua-mcp-pomerium`。Funnel 配置存在 cua 节点的 state 里，重启后自动恢复。example-gateway 本身的系统 tailscaled 不开 Funnel。

## 重启后不掉登录、开机自启

- **登录持久化**：Pomerium 数据存储（databroker）用官方 `file` 后端（`databroker_storage_type: file`），数据在 `~/.local/state/cua-mcp-server/pomerium-databroker/`（700，单元的 `StateDirectory` 建）。会话、claude.ai 动态注册的客户端、刷新令牌都在这里，Pomerium 或整机重启后不用重新授权。
- 这个目录里有令牌：不拷走、不进仓库；删掉它等于让所有人重新登录。
- **令牌时长**：`cookie_expire: 8760h`。GitHub OAuth App 不给刷新令牌，Pomerium 的 MCP 刷新续不了期，所以访问令牌时长就是重连周期，默认 14h，现在一年。
- `cookie-secret`、`shared-secret` 固定在密钥目录；签名密钥按官方默认从 shared secret 派生，也固定。
- **开机自启**：四个用户单元都 enable 在 `default.target`，linger 已开，开机不用登录就起。顺序：`cua-mcp-tailscaled`、`cua-mcp-daemon` → `cua-mcp-proxy`（Requires daemon）→ `cua-mcp-pomerium`（After proxy 和 tailscaled，用 Wants，proxy 重启不连带它）。全部 `Restart=always`。
- **Space 等桌面**：`systemd/cua-spacesd-host.service.d/wait-display.conf`（链接进 `~/.config/systemd/user/cua-spacesd-host.service.d/`），开机时先等 :1 桌面起来再启动 cua-spacesd，否则它没有桌面能力。示例主机那份是直接写的同内容文件。
- **请求大小**：MCP 路由 `max_request_bytes` 设为 16 MiB（默认 4 KiB 会让长命令、上传 413）。
- 验证：`systemctl --user restart cua-mcp-pomerium` 后连接器照常能用。

## 连接器

- 地址：`https://mcp.example.net/mcp`
- 登录：GitHub OAuth App「cua-mcp-server」，回调 `https://mcp.example.net:8443/oauth2/callback`
- 只放行 GitHub 用户 `example-operator`（`config/pomerium.yaml` 的 policy）。

## 密钥（不进仓库）

`~/.config/cua-mcp-server/`（目录 700，文件 600）：`github-client-id`、`github-client-secret`、`pomerium.env`（`IDP_CLIENT_ID=`）、`cookie-secret`、`shared-secret`。
cua 直连 token：两台各自 `~/.cua/host/env-token`；phx 上注册 Space 时 cua 把它存在自己的 600 文件里。

## 常用操作

```
scripts/install.sh          # 链接并启动三个 systemd 单元（可重复执行）
scripts/funnel.sh on|off    # 开/关公网入口（off 即全部断开）
systemctl --user restart cua-mcp-pomerium
journalctl --user -u cua-mcp-pomerium -f
```

## 给其他 agent 加入口

- **同一入口给别人用**：在 `config/pomerium.yaml` 的 policy 里加 GitHub 用户名（`claim/preferred_username`），合进 main 后 `systemctl --user restart cua-mcp-pomerium`。
- **加一台机器**：新机器上 `cua host setup --direct <它的 tailnet IP>:3211 --share desktop`；phx 上 `CUA_ENV_TOKEN=<那台的 env-token> cua spaces add <IP>:3211 --name <名字>`，再 `systemctl --user restart cua-mcp-proxy`。
- **本机 agent 直接用**（不走公网）：`claude mcp add cua -- cua daemon mcp`。

改动直接合进 main，不留分支。

## 每台机器的形态（2026-12-21 起）

每台一个桌面（`desktop-vnc`，:1）、一个浏览器（snap Chromium）、一个 Space（`cua-spacesd-host`，自带 driver）。大家都通过 Space 操作桌面。

- 独立的 `cua-driver.service` 和只为它服务的 `oracle-cua-maintenance.timer` 两台都已 `disable --now`（单元文件还在，要恢复就 `enable --now`）。
- 例外（工具本身不支持外接 Space，不改）：
  - OpenBot（示例主机）按设计自带两块虚拟屏（Xvfb :99/:100）和内置 driver，只能换 driver 二进制，不能接外部桌面或 Space；改它要动 /opt 里会被更新覆盖的脚本。
  - Hermes 的 computer_use 只有 cua-driver 后端，用到时临时起一个 `cua-driver mcp`，操作的是同一个 :1 桌面，用完就退。
  - ChatGPT（Dot / Dot-B）、Grok 是桌面应用，自带的应用内浏览器拆不掉；Codex 的 chrome 后端要在 Chromium 里装它的扩展和本地消息宿主，snap 版 Chromium 不好接，暂不改。

## 按路径传文件（一次性链接）

文件不经过模型：先用 MCP 的 `space_bash`（在 example-gateway 上）要一个链接，再用 curl 直接传。

```
cua-files mint upload   --space example-worker --path /srv/cua-transfer/x/data.tar.gz [--ttl 600] [--overwrite]
cua-files mint download --space example-gateway --path /srv/cua-transfer/x/report.pdf
```

返回 JSON：`url`、过期时间和 curl 示例（上传 `curl -fsS --upload-file ./FILE URL`，下载 `curl -fsS -o ./FILE URL`）。

- **链接本身就是凭证**：256 位随机令牌，只存哈希；只能用一次，默认 10 分钟、最长 1 小时过期；绑定一个操作、一台 Space、一个绝对路径。已存在的文件默认不覆盖。
- 能要链接的前提是已经能在 phx 上跑命令，所以没有扩大权限。`/f/` 这条 Pomerium 路由不要 GitHub 登录，别的路径照旧。
- 收发服务是 `files/cua_files.py`（只用 Python 标准库），`cua-mcp-files.service` 跑在 127.0.0.1:18700。phx 上直接读写；其他 Space 用 `cua sandbox cp` 经 Space 转过去。令牌和中转文件在 `~/.local/state/cua-mcp-server/files/`（700），单个上传上限 250 MB（超过直接 413，链接不作废）。
- 现成组件（rclone serve、copyparty）都没有"一次性、绑定路径、短期"的上传链接，所以这段胶水自己写，收发本身也就几十行。
- Pomerium 的 `timeout_read` 设为 30 分钟（默认 30 秒会把大文件上传 408 掉）。经 Funnel 实测上传约 2.7 MB/s，245 MB 大约 90 秒。
- 访问日志里的路径带令牌，令牌用过即废，所以影响不大。

- 链接只能访问两台既有 Space 之 /srv/cua-transfer 内的普通文件。目录和文件都不跟随任意符号链接；仅保留 the example host 既有的 /srv/cua-transfer/tmp → /tmp 官方别名。该别名下的子目录须由传输用户持有且不可被其他用户写入，文件也须由该用户持有。不能通过 /tmp 或家目录等其他路径直接发链接。
- 无 --overwrite 的存储在最终发布时原子拒绝同名文件，两台机器一致。领取时只允许匹配的上传或下载请求；真实传输开始后链接即消耗，失败时重新申请。下载上限为 1 GiB，上传上限为 250 MiB。
- 链接相当于一次性凭据，不粘贴到共享日志。文件服务仅记状态与字节数；Pomerium 请求日志不记录路径、查询、来源或请求头，既有 journal 和 OAuth 配置不变。

## Funnel 偶发 Bad Gateway

失败的请求没有到达本机任何一层（Pomerium、tailscaled 都没有记录），而且都正好发生在 Tailscale 空闲后重新确认到 Funnel 入口节点的直连路线时。外部压测 15 分钟、空闲最长 200 秒再复用连接，全部成功。缓解：`cua-mcp-keepwarm.timer` 每 25 秒从公网走一遍入口，不让这条路线空闲。

## 两层工具（cua-mcp-gateway，2026-12-21 起）

Pomerium 的 `/mcp` 现在指向 `cua-mcp-gateway`（127.0.0.1:18601，FastMCP 4.2.10，`gateway/gateway.py`），它再连原来的 mcp-proxy（18600）。Claude 和 Gemini 共用。

- **第一层**（直接列出，名字不变）：`list_spaces`、`space_bash`、`space_job`、`space_write`、`upload`、`download`、`file_link`；桌面 `computer_screenshot/click/double_click/move_cursor/type/key/hotkey/scroll/drag/clipboard_get/clipboard_set/window_list/window_focus/launch/get_screen_size/get_accessibility_tree/accessibility_act`；浏览器 `open_url(space, url)`：在那台机器共用的 Chromium 里开新标签页（`sandbox_open_browser` 要求非 snap、root 所有的 Chromium，这两台 arm64 Ubuntu 没有，放在第二层）。
- **第二层**：其余 150 多个工具折叠在 `find_more_tools(query)` 和 `call_more_tool(name, arguments_json)` 后面（FastMCP 自带的 BM25 搜索）。门类写在 `find_more_tools` 的说明里：Space 管理、Space 内服务（`list_tools`/`call_tool`）、更多桌面操作、sandbox、agent、cloud、volume、thread、network、notifications、skills、share。
- **Gemini 兼容**：第一层的参数改写成 Gemini 认的写法（去掉 uint 格式、`["x","null"]` 类型、const/oneOf/anyOf、additionalProperties）。`list_spaces` 的 `labels` 和 `space_job` 的 `env` 这两个可选的自由 map 参数没列出来（要用就走 `call_more_tool`）。实际调用照原样转给 cua。
- `file_link(op, space, path, ttl_seconds, overwrite)` 就是 `cua-files mint`。
- **截图**：computer_screenshot 保留原生 MCP image 图块，并提供不含图像数据的文本与 JSON 摘要。两台既有 Space 可传 space，也兼容原 sandbox 参数。若客户端只有摘要，需使用支持 MCP image 图块的界面查看图像。
- **无状态**：网关用无状态的 streamable HTTP（`stateless_http=True`），没有 Mcp-Session-Id。之前 Gemini 会拿着服务端已经不认的会话号来调用，收到 404 后重新初始化又不带令牌（401），就报 "MCP session with server terminated"。
- 检查：`gateway-venv/bin/python gateway/check.py` 会按 Gemini 的规则检查工具列表，并实际调一次 `space_bash`、`find_more_tools`、`call_more_tool`。
- **回滚**：把 `config/pomerium.yaml` 里 `/mcp` 路由的 `to:` 改回 `http://127.0.0.1:18600`（Pomerium 自动重载）。
- Gemini 会在注册时把工具列表存下来，工具变了要在 Gemini 里重新连接一次。
