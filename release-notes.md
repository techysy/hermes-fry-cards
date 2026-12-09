## 🍟 hermes-fry-cards v0.7.8

> 0.7.7 上线后在 arch 上实机跑 `fry-cards status` 时发现一个崩溃：Hermes 1.0.0 的 `agent.secret_scope` 依赖只在网关进程里存在的模块，网关之外跑 CLI 会直接炸掉整条命令。本版修掉它。

### 🛠 CLI 取密钥不再被 1.0.0 带崩

Hermes 1.0.0 的 `agent.secret_scope.get_secret` 依赖一个只在网关进程里存在的 `hermes_scope` 模块。在网关之外跑 CLI（`fry-cards status` / `verify` / studio）时它会抛 `ModuleNotFoundError`，把整条命令带崩（升级 1.0.0 后实测复现，`status` 走到「Feishu credentials」那行就炸）。现在取密钥失败即退回环境变量，命令正常继续。

### ✅ 验证

- 全量 **1327 passed**，新增 CLI 取密钥降级路径的用例
- ruff / mypy 与基线**逐条比对零新增**

---

## 🍟 hermes-fry-cards v0.7.7

> Hermes 1.0.0 把飞书适配器搬出了 core，官方 feishu 插件自带的 clarify 卡片只给编号按钮。本版让 1.0.0 **继续用 fry 版卡片**（多选勾选 + 卡内输入框 + 点击 toast），同时把 1.0.0 的授权口径原样接进来：谁能点、谁能答、什么时候退卡，一样都不松。

### 🎯 1.0.0 上保留 fry 版 clarify

Hermes 1.0.0 起 feishu 适配器不再由 core 自带，改由官方插件仓 `hermes-official-plugins` 的 `feishu/` 子目录提供，装在 `$HERMES_HOME/plugins/feishu/`。这个插件 2.x 自带 clarify 实现（`adapter_choice_cards.py` 的 `FeishuChoiceCardsMixin.send_clarify`，编号按钮 + 「其他」）。

fry-cards 的卡片更好用：**多选勾选**（点一下打勾、再点提交）、**卡内输入框**（不用切回聊天窗口打字）、**每次点击都有 toast 反馈**。所以 1.0.0 上补丁照旧安装，在运行时把上游的 `send_clarify` 盖掉。

但「保留 fry 版」不等于「绕过 1.0.0 的规矩」——补丁按上游口径接了四件事：

| 上游 1.0.0 的规矩 | fry 版怎么接 |
| --- | --- |
| 谁可以点这张卡 | 用插件自己的 `cards/authz.py::validate_card_action`（管理员/白名单优先，否则走网关授权），旧版 Hermes 才退回适配器自带的 `_is_interactive_operator_authorized` |
| 谁可以回答这个问题 | 保留 `gateway.approval_actor.clarify_refusal`：「只有提问对象（或管理员）能回答」，被拒的人只看到一句 toast，卡片内容一个字不动 |
| 提问结束了卡片怎么办 | 接管 `retire_clarify_card`：超时 / 文字作答 / 被散文取代 / 会话重置时撤掉按钮、卡片变灰——和上游一样不再「看起来还能点」 |
| 迟到的点击 | 所有 clarify 点击都由补丁接管（含已落定 / 已退卡的迟到点击），否则 1.0.0 的路由会拿它自己的空状态把卡片改写成「已过期」，盖掉 fry 版的落定结果 |

> ⚠️ **官方插件升级会覆盖注入**：补丁块落在 `$HERMES_HOME/plugins/feishu/adapter.py` 里，`hermes plugins update feishu` 之后要重跑 `uninstall` + `install` + 重启网关（`fry-cards status` 一眼可查）。

### 🧩 落点解析：core 内置 → 官方插件

补丁现在按「core 内置布局 `<hermes-agent>/plugins/platforms/feishu/adapter.py` → 官方插件布局 `$HERMES_HOME/plugins/feishu/adapter.py`」顺序解析落点，旧版 Hermes 一行不用改。

### 🧮 多选答案按 JSON 数组回传

多选提交原来回传 `"A, B"` 这样的拼接串，Hermes 的 clarify tool 会把它读成**一个**答案。现在按上游契约回传 JSON 数组（`["A", "B"]`），模型拿到的是两个选项；卡片上仍然显示 `A、B` 的可读文本。

### 🛡️ 审批点击授权交给上游

官方插件的审批点击不再走 `_allow_group_message` 群准入门（改由 `validate_card_action` + `approval_refusal` 判定），`_is_interactive_operator_authorized` 这个复核 helper 随之消失。补丁只在旧门仍在时接管审批处理器——helper 缺失时**不**接管（那会 fail-closed，把每一次合法审批点击都拒掉）。

### 🧪 验证

- 全量 **1326 passed**（上版 1320，新增 6 例）：插件点击校验放行/拒绝、「只有提问对象能回答」的 toast 拒绝、退卡去按钮、多选答案的 JSON 数组、注入块把 `validate_card_action` 交给补丁
- 新增 `tests/test_patcher_real_v100.py`：跑**真实** Hermes v1.0.0 源码（固定 tag 拉取），覆盖全部注入锚点、每个 marker 只装一次、产物是合法 Python、重复安装幂等、卸载还原、cron 钩子落点，以及 `was_interrupted` 变量消失后的兜底判定
- ruff **138** errors、mypy **18** errors，与 HEAD 基线**逐条比对零新增**（基线本身在 ruff 0.16 下不是干净的，属既有状态）

### 📦 升级

```bash
HERMES_PYTHON=~/.hermes/hermes-agent/venv/bin/python3
$HERMES_PYTHON -m pip install -U hermes-fry-cards
$HERMES_PYTHON -m hermes_fry_cards verify
$HERMES_PYTHON -m hermes_fry_cards uninstall   # 清掉旧补丁
$HERMES_PYTHON -m hermes_fry_cards install     # 按新落点重打
hermes gateway restart
```

> ⚠️ **Hermes 1.0.0 升级后必须重打补丁**：1.0.0 换掉了网关源码与适配器文件，旧的注入块会随文件替换一起消失（`fry-cards status` 显示 `Patched: no` 即是此意）。
> 若你还跑在旧版 Hermes 上，`install` 照旧只打 core 内置布局，落点不变。

---

完整明细见 [CHANGELOG.md](https://github.com/techysy/hermes-fry-cards/blob/main/CHANGELOG.md)。

**Full Changelog**: [v0.7.6...v0.7.8](https://github.com/techysy/hermes-fry-cards/compare/v0.7.6...v0.7.8)
