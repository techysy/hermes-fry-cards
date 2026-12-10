# 🍟 hermes-fry-cards (薯条卡片)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Hermes](https://img.shields.io/badge/Hermes-%E2%89%A50.14.0-2463eb)](https://github.com/NousResearch/hermes-agent)
[![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-blue)](https://www.python.org/)
[![Release](https://img.shields.io/github/v/release/techysy/hermes-fry-cards?label=Release&color=2563eb)](https://github.com/techysy/hermes-fry-cards/releases/latest)

> 🍟 Hermes Gateway plugin for real-time streaming Feishu/Lark CardKit v2.0 cards

[中文文档](README.md) · [Installation Guide](INSTALL.md)

![A compact Feishu card screenshot with a green completed status indicator, a small profile avatar, and a short chat message bubble. The header reads 回复 余师洋: 晚上好 and the status reads 已完成. The text in the message says 晚上好! 已切换到 nvidia/moonshot/kimi-k3, 有什么需要我处理的? The card sits on a light gray background with a clean, minimal interface and a calm, friendly tone.](assets/collapse.png)

---

## ✨ Features

| Feature | Description |
|---------|-------------|
| 🎴 **Streaming card** | Real-time typewriter output; dynamically renders thinking / tools / answer in order |
| 🔧 **Merged tool-use panel** | Multiple tool calls combine into a single unified panel |
| 🧠 **Reasoning display** | Shows model thinking/reasoning via tags, prefixes, or native API blocks |
| 🎯 **Unified panel** | Reasoning + tools merged into one bottom panel with model name, round count, tool count, duration |
| 📊 **Completion card** | Final card with token usage, duration, context window |
| 🖼️ **Image resolution** | Auto-detects markdown image refs, downloads & re-uploads as Feishu img_key |
| 🛡️ **Message guard** | Auto-terminates updates when message is deleted/recalled |
| 📤 **Auto card split** | Splits into multiple cards near Feishu's 200-element limit |
| 🔔 **Cron delivery** | Delivers scheduled job results as Feishu cards with Markdown |
| 🔙 **Background delivery** | Delivers `/background` (`/btw`) task results as cards |
| 🌐 **Bilingual** | Card text auto-switches based on Feishu client language |
| 🎨 **Customizable** | Header/footer, text sizes, width mode, footer fields |
| 🎯 **Status border** | Header auto-colors by state: blue streaming, green completed, red error |
| ⏱️ **Quick-reply trim** | Hides the status header when no tool calls and duration is under a threshold |
| 🛡️ **Group security boundary** | Group @bot replies get an output boundary (no keys/passwords/internal IPs); DMs unaffected (modular Hermes 0.21+, editable in Studio) |
| ❓ **Clarify button cards** | Option questions render as clickable button cards (single/multi-select + "other" inline input + toast) |
| 🔐 **Approval click fix** | Approval buttons use interactive-callback auth (upstream misused group admission policy and swallowed clicks), with accept/expired/denied toasts |
| 🎛️ **Studio workbench** | `studio` command launches a local Web UI: config forms + **real-builder preview** (4 scenarios × 3 states × chosen model — defaults to the configured model; known vendor families render the official name + logo) + status diagnostics & one-click restart; safe write-back pipeline |
| 🧰 **Studio toolbox tab** | Fourth tab: summarize / translate with one small-model call, reusing the endpoint already in `config.yaml` (`model` / `custom_providers` base_url + api_key). Results show elapsed time and token counts. Credentials stay server-side — never sent to the browser, committed, or logged; the tab writes no config and touches no card |
| 🏷️ **Model alias time-persona** | `model_aliases.json` substring matching + Beijing-time time-window objects auto-switch display names (DeepSeek peak/valley), openclaw-compatible, editable in Studio |
| 🧱 **Markdown guard engine** | Overflow tables losslessly compacted to field lists + 18KB byte budget (progressive streaming trim / head+tail preserved on seal) — no more ~30KB card JSON overflow |
| 🔀 **Interleaved workflow rendering** | Completion panel interleaves reasoning and tool groups in true arrival order (💭→🔧→💭→🔧) |

## 🏗️ Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-en.svg">
  <img src="assets/architecture-light-en.svg" alt="hermes-fry-cards architecture: gateway events flow through the AST hook injection layer into StreamCardController, orchestrated by the streaming/ runtime with 100ms flush throttling; cardkit/ builds card JSON delivered via Feishu CardKit v2.0 API to streaming user cards; cron delivery and failure fallback paths are shown separately">
</picture>

---

## 🚀 Quick Install

### One-line install (recommended)

```bash
curl -fsSL https://raw.githubusercontent.com/techysy/hermes-fry-cards/main/install.sh | bash
```

The script locates Hermes's venv Python, installs the package, runs `verify`, and injects the hooks — then tells you to restart the gateway.

```bash
# Pin a version (default: main)
curl -fsSL .../install.sh | FRY_REF=v0.4.1 bash
# Override the interpreter if auto-detection misses
curl -fsSL .../install.sh | HERMES_PYTHON=/path/to/python3 bash
```

> ⚠️ The script never restarts the gateway itself (a restart from inside a gateway turn would kill it). Run `hermes gateway restart` yourself afterwards.

### AI Agent one-liner

```
curl https://raw.githubusercontent.com/techysy/hermes-fry-cards/main/INSTALL.md
```

### Manual install

```bash
# GitHub (primary)
git clone https://github.com/techysy/hermes-fry-cards.git
# or Gitee mirror (faster in CN)
git clone https://gitee.com/techysy/hermes-fry-cards.git

cd hermes-fry-cards
HERMES_PYTHON=~/.hermes/hermes-agent/venv/bin/python3
$HERMES_PYTHON -m pip install -e .
$HERMES_PYTHON -m hermes_fry_cards verify
$HERMES_PYTHON -m hermes_fry_cards install
hermes gateway restart
```

### Hermes 1.0.0 notes (requires fry-cards >= v0.7.7)

Hermes 1.0.0 moved the Feishu adapter out of core into the official plugin repo
(`hermes-official-plugins`, `feishu/` subdir), installed at `$HERMES_HOME/plugins/feishu/`.
fry-cards >= 0.7.7 is adapted:

- **Patch target is resolved automatically**: core layout -> official plugin layout; older Hermes unchanged.
- **The clarify card is still the fry one**: multi-select toggles + inline input + click toasts, overriding the
  plugin's numbered buttons at runtime. Click authorization, the "only the requester (or an admin) may answer"
  rule and card retirement (buttons dropped after a timeout / typed answer) all follow the 1.0.0 semantics.
- **Approval clicks are authorized by upstream**: the patch no longer takes over the approval handler
  (it would otherwise refuse every legitimate click).
- **A plugin upgrade wipes the injected block**: after `hermes plugins update feishu`, rerun
  `uninstall` + `install` + `hermes gateway restart` (`status` tells you).

> ⚠️ **Install into the right interpreter** (a common 1.0.0 layout pitfall): the gateway may load
> `~/.hermes/installs/<id>/environments/<hash>/venv`, **not** `~/.hermes/hermes-agent/venv`.
> With the wrong interpreter `status` / `verify` still look green, but the gateway log shows
> `ModuleNotFoundError: No module named 'hermes_fry_cards'`: every injected hook fails silently and no
> card is rendered. Check which venv the gateway actually uses, then install and restart:
>
> ```bash
> PID=$(systemctl --user show hermes-gateway.service -p MainPID --value)
> grep -o '[^ ]*installs/[^ ]*venv' /proc/$PID/maps | sort -u   # venv the gateway loads
> HERMES_PYTHON=<that venv>/bin/python
> $HERMES_PYTHON -m pip install -U hermes-fry-cards
> $HERMES_PYTHON -m hermes_fry_cards verify
> $HERMES_PYTHON -m hermes_fry_cards install
> hermes gateway restart
> ```
>
> The package must be installed **before** the restarted process starts, otherwise it keeps the old copy.

---

## ⚙️ Configuration

```yaml
streaming:
  enabled: true
  chat_types: [dm, group]  # Allowed chat types for cards; default = all types (omit to keep old behavior)
  # show_reasoning: true   # Card-level reasoning override (highest priority). Local models with native
                           # reasoning_content: platform-level false stops out-of-card leaks, this true keeps 💭
  header_enabled: true
  footer:
    enabled: true
    fields:
      - [status, elapsed, model, context]
display:
  platforms:
    feishu:
      show_tool_use: true
      show_reasoning: true   # Enable reasoning display
```

| Option | Description | Default |
|--------|-------------|---------|
| `header.enabled` | Status header bar | `true` |
| `header.min_duration` | Quick-reply trim threshold (seconds, 0 = always show) | `0` |
| `footer.enabled` | Footer metadata bar | `false` |
| `panel_expanded` | Keep completion panels expanded | `false` |
| `streaming.show_reasoning` | Card-level reasoning override, highest priority: `streaming.show_reasoning` → `display.platforms.feishu.show_reasoning` → `display.show_reasoning` → `true`. Local models (native `reasoning_content`): set platform-level `false` to stop out-of-card leaks, card-level `true` to keep the 💭 panel | unset (follow platform chain) |
| `chat_types` | Allowed chat types for cards (`dm`/`group`...); omit = all types. Types outside the list fall back to plain text | all (omit) |
| `content_lang` | Language for in-content notices (table compaction / truncation): `zh` / `en` | `zh` |
| `width_mode` | Card width (`default` / `compact` / `fill`) | `default` |
| `ai_summary.enabled` | Add an "🔍 AI summary" segment to completion cards, after the card is confirmed sealed | `false` |
| `ai_summary.min_chars` | Minimum answer length to trigger the summary (short replies cost zero tokens; `0` = always) | `800` |
| `ai_summary.model` | Summary model; empty = auto-pick a flash-tier small model from the endpoint list | `""` |
| `ai_summary.timeout_sec` | Hard timeout for the summary call — a timeout only means "no summary", never a delayed or stuck card | `20` |
| `ai_summary.max_output_chars` | Target summary length (40–600), also enforced as an output-token cap | `160` |
| `show_tool_use` | Show tool-use panels | `true` |
| `show_reasoning` | Show reasoning process (overridable per-card via `streaming.show_reasoning`) | `true` |
| `model_aliases_enabled` | Master switch for model aliases; `false` falls back to truncation (config kept) | `true` |
| `gateway.group_security_boundary.enabled` | Group security boundary master switch (output boundary on group replies; DMs unaffected) | `false` |
| `gateway.group_security_boundary.allow_chats` | Exempt-group whitelist (`oc_xxx`, one per line; listed groups skip the boundary) | `[]` |

---

## 🖥️ CLI

```bash
HERMES_PYTHON=~/.hermes/hermes-agent/venv/bin/python3
$HERMES_PYTHON -m hermes_fry_cards verify     # Verify compatibility
$HERMES_PYTHON -m hermes_fry_cards install    # Inject hooks
$HERMES_PYTHON -m hermes_fry_cards uninstall  # Remove hooks
$HERMES_PYTHON -m hermes_fry_cards status     # Show status
$HERMES_PYTHON -m hermes_fry_cards studio     # Visual config studio (0.0.0.0:8765, local http://127.0.0.1:8765)
```

### 🔁 Studio autostart and keepalive (systemd)

Running `studio` manually keeps it alive only while the terminal process exists. On Linux, install the user service shipped in this repository:

```bash
mkdir -p ~/.config/systemd/user
cp systemd/hermes-fry-cards-studio.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now hermes-fry-cards-studio.service
```

The service starts on login/boot, restarts after an unexpected exit with a 3-second delay, listens on `0.0.0.0:8765` (local `http://127.0.0.1:8765`; other LAN devices use `http://<host-ip>:8765`), and does not open a browser. Requests whose `Host` header is not in the allowlist (`_HOSTS_OK`) are rejected with 403 — keep the port off the public internet, since Studio can write `config.yaml` and Feishu credentials. Inspect status and logs with:

```bash
systemctl --user status hermes-fry-cards-studio.service
journalctl --user -u hermes-fry-cards-studio.service -f
```

> A server with user lingering enabled can keep the service running without an interactive login. If needed, run `loginctl enable-linger "$USER"` (no sudo; subject to local policy). Adjust the service file if your checkout or Hermes Python path differs.

---

## 📝 Update / Uninstall

### Update

```bash
cd hermes-fry-cards && git pull
HERMES_PYTHON=~/.hermes/hermes-agent/venv/bin/python3
$HERMES_PYTHON -m pip install -e .
$HERMES_PYTHON -m hermes_fry_cards uninstall
$HERMES_PYTHON -m hermes_fry_cards install
hermes gateway restart
```

### Uninstall

```bash
HERMES_PYTHON=~/.hermes/hermes-agent/venv/bin/python3
$HERMES_PYTHON -m hermes_fry_cards uninstall
$HERMES_PYTHON -m pip uninstall hermes-fry-cards
```

---

## 🧠 How it Works

```
User sends message
  → Card session created
  → Streaming updates (tool status, text — throttled)
  → Image URL async resolution
  → Completion card (tokens, duration, context)
```

---

## 🔄 Differences from upstream hermes-lark-streaming

This project is independently developed based on [Cheerwhy/hermes-lark-streaming](https://github.com/Cheerwhy/hermes-lark-streaming) v0.12.0. The core streaming engine keeps the upstream AST hook injection architecture, enhanced in three layers:

### ✨ New features

| Feature | Description | Upstream |
|---------|-------------|----------|
| **Unified panel** | Merges reasoning + tool calls into a single bottom panel; `unified_panel_min_duration` auto-hides it when there are no tool calls and the reply is quick | ❌ Reasoning panels stack separately, verbose for multi-round chats |
| **Context progress bar** | Independent `show_context` switch + `context_display_mode` with three modes (`text` / gradient-shaded `bar` / `text_bar`), smart units (k below 1M) | ❌ Footer plain-text percentage only, no toggle |
| **Reasoning panel cap** | `max_reasoning_panels` (default 3); overflow merges into the last panel — supports models without segmented thinking (e.g. deepseek-v4-flash), prevents 300305 element overflow | ❌ Uncapped, long thinking always overflows |
| **Model name truncation** | `truncate_model_name`: `nvidia/moonshotai/kimi-k3` → `⇲kimi-k3`, fixes mobile line wrapping | ❌ Full name shown |
| **Model aliases (time-persona)** | Standalone JSON config at `~/.hermes/model_aliases.json`: `{"mimo": "小虾米"}` substring matching, or time-window objects `{"deepseek": {"name": "梁文谷⚡️", "timeAliases": [{"days": [1,2,3,4,5], "start": "09:00", "end": "12:00", "name": "梁文锋⚡️"}]}}` resolved on fixed Beijing time (UTC+8, half-open windows, cross-midnight, `name` fallback) — byte-compatible with openclaw/claw-fry-cards. Master switch `display.model_aliases_enabled` (hot-reloaded); editable in Studio | ❌ None |

### Model alias config

Independent of `config.yaml`, aliases are written in `~/.hermes/model_aliases.json` (or edited visually in **Studio → 配置 → 模型别名**):

```json
{
  "longcat": "哈基米",
  "mimo": "小虾米",
  "deepseek": {
    "name": "梁文谷⚡️",
    "timeAliases": [
      { "days": [1, 2, 3, 4, 5], "start": "09:00", "end": "12:00", "name": "梁文锋⚡️" },
      { "days": [1, 2, 3, 4, 5], "start": "14:00", "end": "18:00", "name": "梁文锋⚡️" }
    ]
  }
}
```

- **Match**: keys are case-insensitively substring-matched against the full model name (`longcat` → `or/lc/LongCat-2.0` hits), first hit in insertion order wins
- **Time-persona objects**: resolved on fixed Beijing time (UTC+8, host-timezone independent); `days` as array (0 = Sunday) or `"1-5"` / `"0,6"` strings; windows are `[start, end)` half-open with cross-midnight support; no hit falls back to `name`
- **Priority**: alias hit → show alias; miss → fall back to truncation; `display.model_aliases_enabled: false` disables aliases entirely (config kept)
- **Hot reload**: re-read on every render, takes effect immediately on file change

> Full path: `~/.hermes/model_aliases.json`

Behavior default: `show_reasoning` defaults to **true** (upstream defaults to false).

### 🔧 Key fixes (upstream pitfalls)

- **300305 element-limit forced split recovery** — when total card elements exceed Feishu's hard limit, automatically seals the old card and migrates un-created segments to a new one to continue streaming; no longer stuck at "processing" forever
- **Remote image URL filtering** — works around CardKit rejecting remote URLs (`200570 invalid image keys`) by stripping un-uploadable references into code fences
- **Duplicate ID fix system for completion cards** — reasoning `text_el_id` reused end-to-end with indexed unique-ID fallback; upstream's fixed `reasoning_text` collides with streaming-phase elements and leaves cards stuck loading
- **Loading icon cleanup on seal/complete failure** — failed finalization no longer leaves a "processing" state behind

### 🏛️ Internal stability refactor (v0.1.1)

- Unified session lifecycle entry points (idempotent registration/cleanup), interrupt takeover no longer deletes new session mappings, terminated sessions can be rebuilt
- FlushController race protection: completion snapshot prevents redundant reflush, stale timer cancellation prevents double flush
- Traceable failure reasons via `mark_failed(reason=...)` + structured log events + `_yield_to_gateway` as the single fallback decision point
- 15 test files with 9 new stability regression tests; CONFIGURATION / TROUBLESHOOTING docs included

---

## 📄 Attribution

Inspired by [hermes-lark-streaming](https://github.com/Cheerwhy/hermes-lark-streaming) (author Cheerwhy), licensed under MIT. This is an independent development with architecture rewrite and feature enhancements.

## 📄 License

[MIT](LICENSE)
