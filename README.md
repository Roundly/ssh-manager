# ssh-manager

A local SSH inventory and connection desk for macOS. Group wired, Wi-Fi, Tailscale, and other addresses by device, check which path is reachable, and open the saved OpenSSH alias in your terminal. The browser interface is available in English and Simplified Chinese.

## Get started

You need macOS and Python 3.9 or later. The app installer also uses the Xcode Command Line Tools, available through `xcode-select --install`. The Python code uses the standard library.

Clone the repository and install the app from the checkout.

```sh
/usr/bin/git clone https://github.com/Roundly/ssh-manager.git
cd ssh-manager
/usr/bin/python3 install_spotlight_launcher.py
```

Open **ssh-manager** in Spotlight (`⌘ Space`) or open `~/Applications/ssh-manager.app`. The app starts a browser session on `127.0.0.1:18766` and stops the local service a few seconds after the last desk tab closes.

Run the launcher from the checkout for a one-off session.

```sh
./launch.command
```

To try the interface before editing SSH configuration, use `/usr/bin/python3 app.py --read-only --port 0`. Open the full session URL the process prints and press `Ctrl+C` when finished.

## Manage connections

1. Open **Advanced settings** to add a device, enter its addresses and SSH options, and choose its default connection. The inventory groups the saved endpoints under the device’s display name.
2. Choose an endpoint in the inventory. Select the direct route or a saved jump host, then run diagnostics. Direct diagnostics report the Mac’s route and interface, ICMP, the SSH port, and the handshake. Single-hop diagnostics report the jump host’s reachability and authentication, then the forwarded target port and host-key verification.
3. Copy the SSH command or open the connection with Terminal, iTerm2, or Ghostty. The terminal handles account login. Complex OpenSSH configurations, including multi-hop routes, can be tested with the saved alias in a terminal.
4. Save address or route changes after reviewing the proposed diff. The manager backs up the affected SSH files before saving and checks for concurrent edits.

### Import and export

In **Advanced settings**, import a UTF-8 OpenSSH configuration file or paste its text. Select the entries to preview and apply. The following example defines a gateway and a server.

```ssh-config
Host example-gateway
    HostName 192.0.2.10
    User operator

Host example-server
    HostName 198.51.100.21
    User operator
    ProxyJump example-gateway
```

Substitute your own saved hosts for the example addresses. Export a portable OpenSSH `.conf` with supported options, device grouping, and connection notes. The import and export previews flag options they cannot transfer. Pattern-based blocks, conditional directives, and complex includes may require manual configuration review. Export files can contain addresses, usernames, identity file paths, and notes, so review them before sharing.

### Local data

The manager uses your existing `~/.ssh/config` and stores managed entries in `~/.ssh/config.d/robot-manager.conf`. Display names and notes live in the adjacent `robot-manager.json`. Connection notes are also written as comments in the managed OpenSSH file.

SSH configuration backups and their manifests live in `~/.ssh/robot-manager-backups/`. Inventory and diagnostic history are stored in `~/Library/Application Support/Terminal SSH Manager/inventory.sqlite3`. The web service binds to the loopback address and uses a per-session token. Authentication and private keys stay with OpenSSH.

## Use the Codex skill

Copy [the included skill](skills/ssh-manager/SKILL.md) into your user skills directory. If you already have a skill with the same name, review your local copy before replacing it.

```sh
mkdir -p "${CODEX_HOME:-$HOME/.codex}/skills"
cp -R skills/ssh-manager "${CODEX_HOME:-$HOME/.codex}/skills/"
```

In a local Codex session, give the skill a saved device name or SSH alias.

> Use `$ssh-manager` to check how I can reach `example-server` from this Mac.

The skill reads the local SSH configuration, checks the chosen device’s saved routes when the task calls for it, and returns a verified alias when available. It can run while the browser desk is closed. The helper uses the installed app by default. When running it against a source checkout, point it to that directory.

```sh
/usr/bin/python3 -B "${CODEX_HOME:-$HOME/.codex}/skills/ssh-manager/scripts/check_routes.py" \
  --app-dir "$PWD" example-server --check
```

Use the JSON lookup from the repository root to retrieve a configured address and alias.

```sh
/usr/bin/python3 ssh_lookup.py example-server
```

## Optional terminal configuration

The repository also contains a migration helper for a supported zsh and Ghostty setup. Preview its proposed shell edits with `/usr/bin/python3 terminal_setup.py plan`. Use `/usr/bin/python3 terminal_setup.py apply` if the diff matches your setup. The helper makes backups before writing. `./launch.command --repair` also migrates supported SSH entries before opening the desk. The default launcher opens the desk directly.

## Development

```sh
PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m unittest discover -s tests -v
```

## 简体中文

**ssh-manager** 是 macOS 本机 SSH 台账。可以按设备归集有线、Wi-Fi、Tailscale 和跳板地址，先诊断线路，再用保存的别名打开终端。

- 安装后按 `⌘ Space` 搜索 **ssh-manager**。界面右上角可切换语言。
- 「高级配置」支持导入、导出及预览 OpenSSH 配置。确认保存前会显示差异并备份原文件。
- 安装上面的 Codex 技能后，可以输入「用 `$ssh-manager` 检查 `example-server` 的连接」，让 Codex 查询本机台账及当前可用路线。

## License

[MIT](LICENSE)
