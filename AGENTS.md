# AGENTS.md

## Project

Hermes Gateway plugin that injects hooks into `~/.hermes/hermes-agent/gateway/run.py` and `cron/scheduler.py` via AST patching to provide real-time streaming Feishu/Lark CardKit v2.0 cards with typewriter effect.

## Commands

```bash
# All commands must use Hermes's venv Python
HERMES_PYTHON=~/.hermes/hermes-agent/venv/bin/python3

$HERMES_PYTHON -m hermes_fry_cards verify     # Check compatibility (safe, no file changes)
$HERMES_PYTHON -m hermes_fry_cards install    # Inject hooks into run.py and cron/scheduler.py
$HERMES_PYTHON -m hermes_fry_cards uninstall  # Remove hooks
$HERMES_PYTHON -m hermes_fry_cards restore    # Restore from .hermes_lark.bak backup
$HERMES_PYTHON -m hermes_fry_cards status     # Show patch status
$HERMES_PYTHON -m hermes_fry_cards studio     # Visual config studio (0.0.0.0:8765, local 127.0.0.1:8765)

# Install for development
$HERMES_PYTHON -m pip install -e .
$HERMES_PYTHON -m pip install -e ".[dev]"  # test dependencies

# Lint
$HERMES_PYTHON -m ruff check hermes_fry_cards tests
$HERMES_PYTHON -m mypy hermes_fry_cards/

# Run tests (local run.py first, CI auto-downloads from GitHub)
$HERMES_PYTHON -m pytest tests/ -q
```

## Architecture

```
gateway/run.py (Hermes)
  └─ AST-injected hooks (patcher.py defines markers + injection logic)
       │
       ├─ on_feishu_normalize   → patch.on_feishu_normalize() (inline, fixes false thread_id)
       ├─ on_message_started    → controller.on_message_started()
       ├─ on_tool_updated       → controller.on_tool_update()
       ├─ on_answer_delta       → controller.on_answer()
       ├─ on_thinking_delta     → controller.on_thinking()
       ├─ on_interim_already_delivered → controller.on_interim_already_delivered() (already_streamed 兜底：文本已在卡上就吞掉)
       ├─ on_reasoning_delta    → controller.on_reasoning()
       ├─ on_background_review_message → controller.defer_background_review()
       ├─ on_message_interrupted → controller.on_interrupted()
       ├─ on_queued_followup_boundary → patch.on_queued_followup_boundary() (finalize card before drain, set response_previewed/already_sent)
       ├─ on_queued_followup_card_ready → patch.on_queued_followup_card_ready() (pre-create/reuse the follow-up turn's card before the recursion, #37)
       ├─ on_queued_followup_completed → patch.on_queued_followup_completed() (seal the follow-up turn's own card, suppress its plain-text send, #35)
       ├─ on_queued_followup_result   → patch.on_queued_followup_result() (carry deepest completion ID through recursive merge)
       ├─ on_message_completed_wait → controller.on_completed_wait()
       ├─ on_message_aborted    → controller.on_aborted()
       ├─ on_session_aborted    → controller.on_session_aborted() (busy-session /stop)
       ├─ on_background_deliver → controller.on_background_deliver()
       ├─ on_busy_ack           → controller.on_busy_ack() (busy receipt into notice slot, #43)
       ├─ on_turn_redirected    → patch.on_turn_redirected() (redirect: switch cards; else merge notice, #43)
       ├─ on_turn_redirected (REDIRECT_RESOLVED, optional) → same, injected after the _steer unpack BEFORE the 30s busy-ack debounce so a second consecutive interrupt still switches cards (#43)
       ├─ on_background_completion (BG_COMPLETION, optional) → controller.on_background_completion() in
       │    gateway/run_notifications.py's _inject_watch_notification — watch/completion notices merge into
       │    the live card (session_key resolution) or go out as a standalone static card. The patch entry
       │    ALWAYS returns False (#58): the gateway must proceed with its internal-message injection so the
       │    parent session receives the full result and wakes; the turn_busy plain-text duplicate is still
       │    suppressed separately by BG_BUSY_SUPPRESS. Delegation-type completion events carry no
       │    command/started_at fields, so background_completion_text's fallback must not render the
       │    gateway's internal marker line ([ASYNC DELEGATION BATCH COMPLETE …], #54) — bracketed
       │    uppercase-marker first lines fall back to the generic ✅ 后台任务已完成
       └─ on_session_compressed → controller.on_compression() (optional; OBSERVATION-ONLY since #59:
            compression no longer seals the card — the session stays streaming so the normal completion
            hook seals it on the same card; sealing here duplicated delivery as plain text)

cron/scheduler.py (Hermes)
  └─ CronPatcher (patcher.py) injects on_cron_deliver into _deliver_result
       └─ intercepts feishu/lark targets → build_cron_card → send_card_to_chat

plugins/platforms/feishu/adapter.py (Hermes ≤ 0.23.x, core 内置)
$HERMES_HOME/plugins/feishu/adapter.py (Hermes 1.0.0+, 官方插件仓 hermes-official-plugins)
  └─ ClarifyPatcher (patcher.py) appends a marker block at module scope
       └─ clarify.apply_patch() monkey-patches send_clarify + wraps
          _on_card_action_trigger → interactive option buttons, multi-select
          toggles, "其他" inline input (form container) + toast feedback.
          Also wraps _handle_approval_card_action: Hermes gates approval
          clicks with _allow_group_message (group admission policy), which
          rejects every human click on deployments without per-chat rules;
          the wrapper re-gates with _is_interactive_operator_authorized via
          a thread-local bypass (async resolver's second check preserved)
          and adds resolved/expired/unauthorized/deny toast feedback.
          Runtime patch only (no AST surgery); uninstall = block delete.
          State lives in clarify._CLARIFY_STATE (FIFO-capped).
          ── Hermes 1.0.0 起补丁按形态改口径（官方 feishu 插件已迁出 core）：
             · 官方插件自带 clarify 实现（adapter_choice_cards.py 的
               FeishuChoiceCardsMixin.send_clarify）→ 补丁照旧安装，运行时把上游
               实现盖掉（cls.send_clarify），保留 fry 版的多选勾选 + 卡内输入框；
               点击者校验改用插件的 cards/authz.py::validate_card_action（注入块
               用 globals().get("validate_card_action") 交给补丁），旧版 Hermes
               仍走 _is_interactive_operator_authorized；helper 缺失时不得
               fail-closed（那会把合法点击全拒掉）。
             · 保留 1.0.0 的「只有提问对象（或管理员）能回答」规则
               （gateway.approval_actor.clarify_refusal / refusal_text），被拒时
               只给点击者 toast、卡片不改。
             · 接管 1.0.0 的退卡钩子 retire_clarify_card（超时/文字作答/散文取代/
               会话重置时按钮消失、卡片变灰），并让上游实现照旧跑它自己的状态。
             · 所有 clarify 点击都由补丁接管（含迟到点击），否则 1.0.0 的路由会拿
               它自己的空状态把卡片改写成「已过期」，盖掉 fry 版的落定结果。
             · 官方插件的审批点击改由 validate_card_action / approval_refusal 授权，
               不再走 _allow_group_message，_is_interactive_operator_authorized 随之
               消失 → 补丁只在旧门仍在时接管审批处理器（approval_gate_needs_helper()），
               否则保持上游实现。

StreamCardController (singleton, controller.py)
  ├─ CardSession per message (state machine: IDLE→CREATING→STREAMING→COMPLETED/FAILED/ABORTED)
  │   └─ stream segments: CardSession.segment_state (SegmentState)
  ├─ _session_keys — Hermes session_key → active CardSession mapping for precise /stop handling
  ├─ _interrupt_map — old_message_id → new_message_id mapping for interrupt redirect
  ├─ FlushController (streaming/flush.py) — throttles CardKit updates (500ms)
  ├─ ToolUseTracker (streaming/tooluse.py) — tracks tool call lifecycle with icon/status mapping
  ├─ UnavailableGuard (streaming/unavailable_guard.py) — auto-terminates on message delete/recall
  └─ ImageResolver (streaming/image.py) — async download + re-upload markdown images as Feishu img_key

Streaming card runtime (streaming/)
  ├─ controller.py — StreamingController: create card, flush, split/rollover, and cron delivery orchestration
  ├─ session.py — CardSession per message (state machine: IDLE→CREATING→STREAMING→COMPLETED/FAILED/ABORTED)
  ├─ segments.py — SegmentState: flat segment list (reasoning / answer / tool), same-type appends, cross-type creates new
  ├─ segment_helper.py — CardKit action builders, element estimates, and tool split point selection
  ├─ text.py — reasoning tag parsing and final answer text cleanup
  ├─ flush.py — FlushController: throttles CardKit updates (base = streaming.flush_interval_ms, default 500ms;
  │              adaptive down-throttle: single stream_element full text >8KB → ≥1s, >16KB → ≥2s (#52, judged by
  │              the largest single element, not the flush cumulative sum); flush payload >16KB → ≥500ms,
  │              >40KB → ≥800ms (#46); element tiers take precedence; never below base)
  ├─ tooluse.py — ToolUseTracker: tool call lifecycle tracking with icon/status mapping
  ├─ image.py — ImageResolver: async download + re-upload markdown images as Feishu img_key
  ├─ summary.py — completion-card AI summary: gate (switch + min_chars), small-model call, sealed-card
  │              element patch (add_elements), separate journal state/fry-cards-ai-summary.json + startup
  │              re-apply (called from controller._sweep_stale_cards, before the stale-card sweep).
  │              Model return passes cardkit/summary_guard.sanitize_summary_text at element-build time;
  │              monologue returns → no element / no CardKit request at all (run_completion_summary).
  └─ unavailable_guard.py — UnavailableGuard: auto-terminates on message delete/recall

llm.py — stdlib-only OpenAI-compatible /chat/completions client (zero new runtime deps)
  ├─ resolve_llm_endpoint: base_url+api_key from config.yaml model → provider matching model.base_url → any
  ├─ endpoint_model_ids / default_small_model: same-endpoint candidates, flash/lite/turbo tier preferred
  ├─ build_summary_messages / build_translate_messages: material wrapped in <content>, embedded instructions
  │   declared inapplicable (prompt-injection hygiene), input char cap applied before the request
  └─ chat_completion: blocking urllib (call via asyncio.to_thread); every failure raises LLMError whose
      text is key-masked and length-capped (≤300 chars, incl. the JSON error.message branch — upstream
      risk-control prose is otherwise hundreds of chars)

FeishuClient (feishu.py) — lark-oapi SDK wrapper
  ├─ CardKit streaming API — update single elements at 100ms intervals

Card templates (cardkit/)
  ├─ builder.py — builds Feishu card JSON
  │   ├─ _build_header — card-level header with status-based theming (blue/green/red)
  │   ├─ build_streaming_card_v2 — initial streaming CardKit v2 card (header_enabled, text_size)
  │   ├─ build_complete_card — final card, renders segments in order (header_enabled, body_text_size, footer_enabled, footer_text_size, panel_fields)
  │   │   └─ unified panel header + footer share one field pool (status/elapsed/speed/cache/tokens/context/model);
  │   │      panel adds exclusive reasoning/tools counts; driven by streaming.footer.fields / display.platforms.feishu.panel_fields
  │   ├─ build_cron_card — static card for cron delivery
  │   └─ build_background_card — static card for background task delivery
  ├─ markdown.py — CardKit markdown normalization and table/image helpers
  └─ i18n.py — localized CardKit labels

Studio (studio/ — visual config workbench, stdlib http.server + native JS only)
  ├─ server.py — whitelist validation / refuse-write (409) / backup rotation / atomic merge;
  │              real-builder preview (4 scenarios × streaming/completed/error × chosen model); structured status collect.
  │              Preview model selector: candidates = config `model.default` + models seen in
  │              `custom_providers`/`providers`/`fallback_*` + bundled vendor-family samples
  │              (`/api/state.preview`); footer `logo_image_key` is served as a local static PNG route
  │              `/assets/vendor-logos/<file>` (allowlist = VENDOR_LOGO_RULES, no arbitrary paths)
  │              instead of a Feishu img_key, so family→official-name + logo rendering matches production
  ├─ tools.py — 「工具箱」tab backend: POST /api/tools (summary/translate) + /api/state.tools.
  │              Credentials are read from config.yaml server-side only — never returned to the browser,
  │              never logged (endpoint errors re-masked at the route as defence in depth); endpoint-side
  │              failures answer 200 + ok:false + human-readable error, invalid input stays 400;
  │              Host gate applies to this route too. Writes no config.
  └─ web/ — index.html + style.css + preview.js (CardKit JSON→DOM renderer) + app.js (form/status/save)
            + tools.js (toolbox tab; talks to /api/tools through window.FryStudio.{api,toast,esc,i18n,
            onStateLoaded} — app.js publishes that bridge and replays the last /api/state to late listeners)
```

## Key Constraints

- Hermes `>= 0.14.0` (2026.5.16) required. `patcher.py` targets specific function names in Hermes's `gateway/run.py` (`_handle_message_with_agent`, `progress_callback`, `_stream_delta_cb`, `_interim_assistant_cb`) and `cron/scheduler.py` (`_deliver_result`). If Hermes changes these, `verify` will catch it.
- Hermes 1.0.0 起的两点结构变化（`tests/test_patcher_real_v100.py` 用真实 v1.0.0 源码守着）：
  - feishu 适配器从 core 迁到官方插件仓（`hermes-official-plugins` 的 `feishu/` 子目录），装在
    `$HERMES_HOME/plugins/feishu/`；clarify 补丁的落点按「core 内置 → 官方插件」顺序解析。
    1.0.0 上**保留 fry 版 clarify**：补丁照旧安装并盖掉上游的 `send_clarify`，但点击者校验、
    「只有提问对象能回答」的规则、退卡钩子都按 1.0.0 的口径走（见架构图 ClarifyPatcher 一节）。
    注意：官方插件升级会覆盖被补丁的 `adapter.py`，升级后要重跑 `install`（`status` 可查）。
  - 排队续轮分支不再绑定 `was_interrupted` 局部变量（改成内联读 `result.get("interrupted")`）；
    中断钩子从 `result` 兜底判定打断，`result` 非 dict 时按「未打断」处理。
- The interrupt hook is injected at the `"Restart typing indicator"` comment in `_run_agent`. It fires when `was_interrupted and next_message_id` are both truthy. `on_interrupted` takes `map_completion` (#65): the busy-REDIRECT entry passes `map_completion=True` so `_interrupt_map` redirects the redirected turn's completion to the new card; the plain message.interrupted entry passes `map_completion=False` — a user's new message starts its own turn, the old turn's tail is recorded in `_interrupted_tails` (FIFO-capped) and its late completion is dropped instead of leaking onto the new card.
- The completion hook installed into `gateway/run.py` is async: `on_message_completed_wait` awaits queued CardKit creation/finalization before setting `already_sent`. Upgrades must rerun `uninstall` + `install` so older sync completion hooks are removed from Hermes gateway.
- The `_thinking_hook` has a `not already_streamed` guard (patcher.py:103) — thinking deltas are skipped once answer streaming has begun. A second branch (#T-345) covers `already_streamed=True`: platform-level `display.platforms.feishu.show_reasoning: true` puts core on the `_reasoning_leads` path (`stream_deltas_enabled=False`), so 1.0.0's `interim_assistant_cb` routes already-streamed interim text to `on_commentary` (a separate chat message) instead of `on_segment_break`. The interim text had already entered the card via the delta callback, so the gateway posted a duplicate outside the card. The hook now calls `on_interim_already_delivered`, which returns True (and swallows the interim) when the text is already on the card's answer segment (exact or prefix match, whitespace-normalized); when it is not, the interim is passed through for core to deliver. Decoupled from the platform switch either way.
- Tool panel renders only the last `MAX_TOOL_PANEL_STEPS` (30) steps (#46): header keeps the total count, older steps collapse into a one-line summary. `estimate_tool_elements` applies the same cap so split/rollover accounting stays consistent — light-step panels become bounded and stop splitting; heavy-step panels still split via the (uncapped-below-30) threshold math.
- Reasoning text is clamped to `_REASONING_MAX_BYTES` (10KB, `cardkit/markdown.py`) with a head-summary + tail window (#52) in both full-text resend paths: streaming `cardkit_stream_element` (unbounded reasoning reached 28.8KB per push / 1.3MB per turn, saturating Feishu client rendering) and the completion card's unified reasoning panels (would otherwise approach the ~30KB card JSON limit stacked on the clamped answer). `FlushController.adapt_payload_size` also gains element-size tiers (>8KB → ≥1s, >16KB → ≥2s) keyed on the largest single element sent this flush — the payload cumulative sum would mis-bucket many small elements.
- Completion cards render tool groups compact (`_build_tool_panel(compact=True)`: title rows only, no detail/output; #53) because the full-card rebuild resubmits panel sub-elements the server already counted from streaming history, crossing the 200-element hard limit → 300305. When completion still hits 300305, `_do_complete_card_inner` strips the unified panel (`strip_unified_panel`, matched by `UNIFIED_PANEL_ELEMENT_ID`) and retries once — body and status take priority — before the overflow fallback. The fallback replace advances `session.sequence += 2`: the loading-icon delete already consumed N+1, reusing it returns 300317 and the fallback card never lands.
- The NORMALIZE hook (`on_feishu_normalize`) is injected at `source = event.source` in `_handle_message`, before any other processing. It detects Feishu quoted messages with a false `thread_id` (set by the Feishu adapter but absent in raw event) and clears it, preventing `_reply_anchor_for_event` from returning the wrong ID.
- The `anchor_id` mechanism: for Feishu quoted messages, `_reply_anchor_for_event(event)` returns `reply_to_message_id` instead of `event.message_id`. The START hook passes both — `message_id` for session identity and streaming callback lookup, `anchor_id` for card delivery (reply target). Sessions are registered under both keys.
- Reasoning display depends on upstream providing `<thinking>`/`<thought>`/`<antthinking>` tags or `Reasoning:\n` prefix in text. Native API reasoning blocks (Anthropic extended thinking, DeepSeek reasoning_content) are available via `on_reasoning_delta` hook when reasoning display is enabled. Resolution chain: card-level `streaming.show_reasoning` (highest priority, external local-model feedback — platform-level `false` stops Hermes core `_reasoning_leads` out-of-card interim leaks while card-level `true` keeps the 💭 panel) → `display.platforms.feishu.show_reasoning` → `display.show_reasoning` → default True. `Config.show_reasoning_value()` also returns the winning source key; the `on_reasoning` gate's early-exit logs one `logger.debug` per source change (not per delta).
- CardKit v2.0 elements (collapsible_panel, streaming_mode) only work with `"schema": "2.0"` cards.
- Streaming cards use a single CardKit card for the message lifecycle: elements are dynamically created in event arrival order. When CardKit creation fails, the plugin yields to the Hermes Gateway default reply.
- The follow-up drain hooks manage card lifecycle for Hermes's queued follow-up messages (triggered when `busy_text_mode: queue` or `busy_input_mode: queue`). `on_queued_followup_boundary` is injected at `was_interrupted = result.get("interrupted")` in `_run_agent` (1.0.0 起该局部变量已删，改锚 `if not result.get("interrupted"):` 所在的 `_run_agent_queued_followup`) — it finalizes the current card and sets `response_previewed`/`already_sent` on the result dict before the drain loop processes the queued message. `on_queued_followup_result` is injected at `return _preserve_queued_followup_history_offset(...)` and uses `setdefault` to carry the deepest `_hermes_lark_completion_id` back through the recursive merge chain.
- The COMPLETE hook uses `_lark_completion_id = agent_result.get('_hermes_lark_completion_id') or event.message_id` — in follow-up scenarios the deepest message_id propagates up via `on_queued_followup_result`, ensuring the correct card session is finalized. Non-follow-up scenarios fall back to `event.message_id`. On card-sent it also passes `is_interrupted=bool(agent_result.get('interrupted'))` (#65: the card seals as stopped, keeping streamed body) and pops `last_reasoning` — Hermes 0.23.1+ (#7251) would otherwise re-post the reasoning block as a standalone message after the card already rendered the 💭 panel.
- Config hot reload (#71): `_streaming_sec()` reads through `_reload()` (mtime_ns+size guard, RLock, corrupt-YAML keeps last-good, non-dict YAML → `{}`); changing any `streaming.*` style key applies to the NEXT created card without a gateway restart. `_raw` short-circuits `_reload` only for test injection — `_load()` marks `_raw_is_disk` so production reads (e.g. `_platform_cfg` credential fallback) can never freeze the hot cache. Running cards keep the style they were created with.
- Actual routed model on card (LiteLLM-style proxies, e.g. the 10R gateway): the COMPLETE hook passes `served_model` — preferring `agent_result["served_model"]` (upstream projection when present) and falling back to `agent.last_served_model`. That slot has TWO feeders: Hermes' header hook (#54864, reads `x-litellm-model-id` / `x-litellm-model-api-base`) and the plugin's own body capture — `install_served_model_body_capture` (installed from the START hook via `ensure_served_model_capture`, per-completions-instance guarded) wraps `agent.client.chat.completions.create` plus the `_create_request_openai_client` factory so the response body / chunk `model` field lands on the same slot. Routing proxies like 10R rewrite the body model to the actually-served name (probe: request `cbcn/hy4-preview` → body `model: hy4-preview`) while emitting no routing header, so the body capture is what makes it work — zero proxy-side change. Ordering: the header hook runs first per response (clobbers to None when absent) and the body capture writes after (create return / first chunk), so the body value wins. Footer/panel `model` field shows the served model directly (combo names never reach the card) with NO emoji — the family-emoji proposal was rejected. The vendor PNG logo renders in the unified panel header `icon` slot (`custom_icon` with `icon_expanded_angle=0`, replacing the default expand/collapse arrow when a vendor asset is hit; validated at CardKit create time) and in the expanded-area strip (`logo_image_key` via `resolve_vendor_logo_image_key`, assets bundled from @lobehub/icons-static-png, config `display.vendor_logo` default on). Header icon falls back to the default arrow when no vendor asset hit / upload failed / config off. The capture rides the class-level factory patch (`ensure_served_model_capture_class` on `agent.client_lifecycle.ClientLifecycleMixin`, applied from the START hook before any API call) so warm-cache agents capture their FIRST call of the turn — the ctx-level install runs too late for streams created before it (tool-less turns missed). Streaming wrap is a thin delegator for BOTH async streams (`__aiter__/__anext__`, openai.AsyncStream) and sync streams (`__iter__/__next__`, openai.Stream — the AIAgent chat path builds sync clients); other objects pass through. Fail-open everywhere (no OpenAI surface / unassignable SDK attrs / old Hermes → no capture, no logo).
- The background deliver hook (`on_background_deliver`) is injected in `_run_background_task` (in `gateway/run_turn.py` on older Hermes, or `gateway/run_background.py` on Hermes >= 0.22.6 / 0.23+) after `adapter.extract_images(response)`. It uses `ReplyMessage` API with `event_message_id` as anchor, so cards land in the correct topic. On success, `text_content` is cleared to avoid duplicate text delivery, while images and media files continue through the original Hermes loops. On failure, the original Hermes delivery logic runs as fallback.
- Notices (#43) render Hermes's text raw — no `💡 提示` label. Zones: in-progress notices (kind `busy`/`redirect`) go to the card BOTTOM (streaming: before loading; completed: before footer), post-turn receipts (kind `background`) stay at the TOP. `on_interrupted` clears the old card's progress notices on redirect so the sentence is not rendered twice.
- Synthetic turn ids (background completion receipts, e.g. `["completion", <task>, <ts>]`) are detected in `on_message_started` (`_is_synthetic_turn_id`) and treated like `syn-*` turns: the card is sent via `send_card_to_chat` instead of `reply_card_by_id` (which would fail 99992354); the id is kept as the session key.
- The answer hook marks Hermes's stream consumer via `patch.mark_stream_delivered` when a delta is consumed: it installs `has_durably_delivered_text` (the duck-typed query point in `_run_agent_stream_confirmed_final_delivery`) backed by `controller.stream_card_healthy`, so `_run_agent_mark_streamed_delivery` takes the suppression branch instead of logging the "Normal final-send NOT suppressed" duplicate-risk warning. Synthetic turns carry no `event_message_id` — the mark and the health query both fall back to `session_key` (#48). `on_completed_wait` marks the text fallback when sealing fails so the gateway's `already_sent` is undone and the final text still delivers.
- Group tool gating (#55) is injected before the `return enabled, disabled` in `_resolve_turn_toolsets` (gateway/run_turn.py; MODULAR-ONLY, OPTIONAL anchor). When `gateway.group_security_boundary.enabled`, non-admin group turns drop the built-in write/execute toolsets (`execute_code`/`terminal`/`file`/`computer_use` — query-class toolsets stay available); `non_admin_allowed_toolsets` is a strict allowlist, `non_admin_disabled_toolsets` extends the default deny, and the denylist always wins over the allowlist so a config typo cannot reopen the boundary. Admin resolution reuses Hermes's slash-command policy (`gateway.slash_access.policy_for_source(self.config, source).is_admin`); when it cannot resolve (module missing / `allow_admin_from` unset for the scope / exception) the gate fails OPEN — never lock out the owner. Cached agents keep build-time toolsets: restart the gateway (or `/new` the group session) after enabling.
- Completion-failure diagnostics log `recursive=` (full-tree element count, `count_elements_recursive`, #56) next to `card_elements` — Feishu's 300305 counts the whole card tree, so the top-level `len(body.elements)` undercounts badly when the unified panel nests tool/reasoning panels.
- Completion-card AI summary (`streaming.ai_summary.*`, default OFF) runs **after** the card is sealed, never inside the streaming path. Facts established by live CardKit probes on arch (card entities only, never delivered to a chat) — keep them in mind before changing this:
  * A card already `close_streaming`-ed + fully rebuilt **does** accept further `cardkit_batch_update` (`add_elements` with `append` or `insert_before` an existing element id). So the summary adds exactly ONE element and NEVER rebuilds the whole card — a rebuild re-submits panel sub-elements the server already counted (#53's 300305 path).
  * `sequence` must strictly increase: reusing any already-consumed value (including 0) returns 300317; jumping ahead is fine (probe used +95). The scheduled patch uses `session.sequence + 1` (card is terminal, nothing else advances it); startup re-apply jumps by `_RECOVERY_SEQ_JUMP` (1000) to clear whatever the dead process consumed.
  * `insert_before` a missing element id returns 300315 `not find elementID` — hence the `append` fallback (next sequence), and `has_unified_panel(card)` checked locally to skip a doomed request.
  * A duplicate `element_id` returns 300301 `Duplicate ID` — so a re-applied summary after restart fails cleanly instead of drawing two summary lines.
  * The gate must use the `is_error` / `is_aborted` flags captured **before** the rebuild, NOT `session.state`: `_do_complete_card_inner` overwrites state to COMPLETED on a successful send even for error/aborted turns (the ABORTED restore happens later in `on_completed_wait`). Judging by state would summarize aborted cards.
  * Element-budget gate before spending tokens: if the sealed card's recursive element count (#56 `count_elements_recursive`) already exceeds `ELEMENT_THRESHOLD - 1`, the extra element would hit 300305 anyway, so the summary is skipped **without calling the model at all**.
  * Failure discipline: no credentials / timeout / endpoint error / failed update ⇒ log and leave the card exactly as it is. The summary never touches `already_sent`, the text-fallback path, or the card state machine, and it is scheduled fire-and-forget after the seal (so it cannot delay completion).
  * Journal lives in `state/fry-cards-ai-summary.json`, deliberately separate from `fry-cards-live.json`: entries are removed only once the element is confirmed applied, and recovery re-applies them at startup (≤3 attempts) **without** letting the stale-card sweep mark a completed card "aborted".
- Measured cost of one completion summary (10R endpoint, `cbcn/deepseek-v4.1-flash` / `cbcn/glm-5.3-flash`): ~1.2KB answer → 850–900 tokens total, 1.7–3.7s wall clock. `cbai/hy4-flash` was hitting upstream channel risk control (403/503) during these runs — that is exactly the degradation path, the card still sealed normally.
- AI summary monologue guard (`cardkit/summary_guard.py`, 12-10, ported from feige `fix/summary-monologue-guard`): small reasoning models (MiniMax-M3.1-Flash, hy4, GLM) sometimes write their chain-of-thought / multilingual monologue / multiple drafts / counting fragments straight into `content`. `sanitize_summary_text` strips `<think>/<thought>/<reasoning>/<thinking>` blocks, accepts summary tags case/whitespace/HTML-entity/broken-bracket tolerant and takes **only** the text inside the last valid tag pair, strips monologue and counting lines, then rejects the whole thing if it still looks like monologue (structural English-planning/jargon heuristics). Two gates: `build_ai_summary_element` sanitizes before element construction; `run_completion_summary` skips the CardKit request entirely when the resulting body is empty. Failure direction is "no summary" (the answer is already on the card) — never a half-leaked thought. Do not lower the guard to rescue an occasional empty summary; `tests/test_summary_guard.py` (30 cases) locks all three reported shapes plus non-regression.
- Answer-tail self-correction guard (`streaming/text.py::strip_trailing_self_correction`, 12-10): MiniMax-class models sometimes append a meta paragraph correcting their *previous* turn into the current final answer (`另外，前面我说…拼错了，抱歉`). This is unrelated to the AI summary above — the text arrives through the normal `_answer_hook` stream, so the summary guard never sees it. `SegmentState.strip_trailing_self_correction()` runs once at completion (right before `active_segments()` / full-card rebuild), on the last ANSWER segment; it removes a trailing (or standalone) paragraph only when all three hold: meta lead (`另外/补充/更正/PS…`), self-reference to a previous statement (`前面/刚才/上一条 我说`), and a correction/apology marker (拼错/更正/抱歉/NXDOMAIN…). Streaming deltas are deliberately untouched (no full paragraph yet). Normal apologies without self-reference, corrections in the middle, and single-paragraph answers are left alone — `tests/test_text.py` + `tests/test_segments.py` lock the screenshot shape and non-regression.
- Commit messages: body should use bullet list format (unnumbered `- item`).
