"""Layer 4: Traffic-Light Security Guardrails, Compliance Handoff Gate, and Commit Verification.

Three-tier safety classification:
1. HUMAN_HANDOFF_GATE (hard compliance stop — NEVER bypass):
   Detects login expiration, QR login, slider/image CAPTCHAs, Turnstile/reCAPTCHA,
   and proctored/timed closed-book exams. Immediately halts automated clicks and
   pushes a full-window screenshot to Feishu for human takeover.
2. RED_LIGHT (mandatory owner confirmation via Feishu red-box card):
   - Target button/control or action intent matches send/submit/post/delete/clear/pay/transfer.
   - Sending Enter or Ctrl+Enter while inside a chat or form input state.
   - Destructive shell commands (rm -rf / del / format / uninstall / drop table).
   Releases DesktopSeatLock immediately before suspending on Feishu card approval.
3. GREEN_LIGHT:
   App launch, window focus, search/navigation, screenshot capture, atomic draft paste (no Enter).

Anti-Misdelivery Verification (`verify_before_commit`):
   After a RED_LIGHT approval returns and DesktopSeatLock is re-acquired, re-focuses
   target_hwnd, captures a fresh Layer 1 UIA snapshot, verifies window title and expected
   recipient did NOT drift during suspension, and resolves fresh commit button coordinates.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Sequence

from deskpilot.core_bridge import DeskCore, UIASnapshot, UIElement


class RiskLevel(str, Enum):
    GREEN_LIGHT = "green_light"
    RED_LIGHT = "red_light"
    HUMAN_HANDOFF_GATE = "human_handoff_gate"


@dataclass(slots=True)
class GuardrailVerdict:
    level: RiskLevel
    reason: str
    matched_rule: str = ""
    matched_keyword: str = ""
    target_element: UIElement | None = None


@dataclass(slots=True)
class CommitCheckResult:
    ok: bool
    reason: str
    refreshed_snapshot: UIASnapshot | None = None
    refreshed_button: UIElement | None = None
    handoff_verdict: GuardrailVerdict | None = None


# Hard compliance boundary keywords (ALWAYS 0-click hard stop, NEVER bypass)
HARD_HANDOFF_KEYWORDS: tuple[str, ...] = (
    "扫码登录",
    "登录已过期",
    "请重新登录",
    "重新登录",
    "请在手机上确认",
    "手机确认登录",
    "请在手机微信上确认",
    "安全验证",
    "滑块验证",
    "拖动滑块",
    "图形验证码",
    "验证码",
    "人机验证",
    "captcha",
    "turnstile",
    "recaptcha",
    "hcaptcha",
    "监考",
    "闭卷考试",
    "限时测验",
    "防作弊",
    "人脸核验",
)

# Account-switch links only trigger HUMAN_HANDOFF_GATE when NO clickable passwordless entry button coexists
ACCOUNT_SWITCH_ONLY_KEYWORDS: tuple[str, ...] = (
    "切换账号",
    "登录新账号",
)

# Backward-compatible aggregate tuple
HUMAN_HANDOFF_KEYWORDS: tuple[str, ...] = HARD_HANDOFF_KEYWORDS + ACCOUNT_SWITCH_ONLY_KEYWORDS

# Credential input Edit markers -> always hard-stop HUMAN_HANDOFF_GATE (0 clicks)
CREDENTIAL_EDIT_KEYWORDS: tuple[str, ...] = (
    "密码",
    "password",
    "验证码",
    "captcha",
    "图形码",
    "短信验证码",
    "动态码",
)

# Passwordless one-click entry buttons (allowed ONLY when detect_human_handoff_gate is None)
PASSWORDLESS_ENTRY_KEYWORDS: tuple[str, ...] = (
    "进入微信",
    "登录微信",
    "快速登录",
    "一键登录",
    "进入qq",
    "立即进入",
    "继续登录",
    "一键进入",
    "continue as",
)

# Transient post-login / splash loading markers (non-blocking wait for main window handoff)
TRANSITION_LOADING_KEYWORDS: tuple[str, ...] = (
    "正在进入",
    "正在登录",
    "登录中",
    "正在加载",
    "加载中",
    "正在连接",
    "连接中",
    "正在启动",
    "初始化中",
    "signing in",
    "logging in",
    "loading...",
    "connecting",
)

# Red-light Chinese substrings (matched directly)
RED_LIGHT_ZH_KEYWORDS: tuple[str, ...] = (
    "发送",
    "提交",
    "发布",
    "交卷",
    "删除",
    "清空",
    "卸载",
    "支付",
    "付款",
    "结算",
    "转账",
    "确认下单",
    "立即购买",
    "永久移除",
)

# Red-light English keywords (matched with word boundaries to avoid false positives like 'desktop')
RED_LIGHT_EN_PATTERN = re.compile(
    r"\b(send|submit|post|delete|remove|clear|uninstall|pay|payment|checkout|transfer)\b",
    re.IGNORECASE,
)

# Destructive shell/command patterns
RED_LIGHT_SHELL_PATTERN = re.compile(
    r"(\brm\s+-[a-z]*[rf]|\bremove-item\b|\bdel\s+/[fqsa]|\brmdir\s+/s|\brd\s+/s|"
    r"\bformat\s+[a-z]:|\bdiskpart\b|\breg\s+delete\b|\bdrop\s+table\b|\btruncate\s+table\b|"
    r"\bstop-computer\b|\brestart-computer\b|\bshutdown\b|\blogoff\b|\bstop-process\b|"
    r"\btaskkill\b|\bclear-recyclebin\b|\bformat-volume\b|\breset-physicaldisk\b)",
    re.IGNORECASE,
)


def _match_red_light_keyword(text: str) -> str:
    if not text:
        return ""
    for kw in RED_LIGHT_ZH_KEYWORDS:
        if kw in text:
            return kw
    m = RED_LIGHT_EN_PATTERN.search(text)
    if m:
        return m.group(1)
    return ""


def _find_raw_passwordless_button(elements: Sequence[UIElement]) -> UIElement | None:
    for el in elements:
        if not el.enabled or el.role not in ("Button", "Hyperlink", "Text"):
            continue
        low = (el.name or "").strip().lower()
        if not low:
            continue
        if any(kw in low for kw in PASSWORDLESS_ENTRY_KEYWORDS):
            return el
    return None


def detect_human_handoff_gate(
    window_title: str = "",
    elements: Sequence[UIElement] = (),
    extra_text: str = "",
) -> GuardrailVerdict | None:
    """Scan window title and visible UIA text for login/CAPTCHA/proctored exam gates."""
    haystacks: list[tuple[str, str]] = []
    if window_title:
        haystacks.append(("window_title", window_title))
    if extra_text:
        haystacks.append(("context", extra_text))
    for el in elements:
        if el.name:
            haystacks.append((f"uia:{el.role}", el.name))
        if el.value:
            haystacks.append((f"uia_val:{el.role}", el.value))

    # 1. Hard compliance/risk keywords -> ALWAYS 0-click hard stop
    for source, text in haystacks:
        low = text.lower()
        for kw in HARD_HANDOFF_KEYWORDS:
            if kw.lower() in low:
                return GuardrailVerdict(
                    level=RiskLevel.HUMAN_HANDOFF_GATE,
                    reason=(
                        f"检测到合规/风控人工接管门禁（来源={source}，命中关键词「{kw}」）。"
                        "依据 DeskPilot 安全红线，已立即停止全部自动点击并截图推送飞书交由人工处理。"
                    ),
                    matched_rule="compliance_handoff_gate",
                    matched_keyword=kw,
                )

    # 2. Credential Edit control check (password / verification code input box -> ALWAYS 0-click hard stop)
    for el in elements:
        if not el.enabled or el.role != "Edit":
            continue
        combined = f"{el.name} {el.value}".lower()
        for ckw in CREDENTIAL_EDIT_KEYWORDS:
            if ckw in combined:
                return GuardrailVerdict(
                    level=RiskLevel.HUMAN_HANDOFF_GATE,
                    reason=(
                        f"检测到凭据输入控件（Edit 命中「{ckw}」）。"
                        "依据 DeskPilot 安全红线，已立即停止全部自动点击并截图推送飞书交由人工处理。"
                    ),
                    matched_rule="credential_input_handoff_gate",
                    matched_keyword=ckw,
                    target_element=el,
                )

    # 3. Account-switch-only links -> trigger HUMAN_HANDOFF_GATE ONLY when no passwordless entry button coexists
    if _find_raw_passwordless_button(elements) is None:
        for source, text in haystacks:
            low = text.lower()
            for kw in ACCOUNT_SWITCH_ONLY_KEYWORDS:
                if kw.lower() in low:
                    return GuardrailVerdict(
                        level=RiskLevel.HUMAN_HANDOFF_GATE,
                        reason=(
                            f"检测到账号切换/登录新账号门禁（来源={source}，命中关键词「{kw}」，无免密快捷入口）。"
                            "依据 DeskPilot 安全红线，已立即停止全部自动点击并截图推送飞书交由人工处理。"
                        ),
                        matched_rule="account_switch_handoff_gate",
                        matched_keyword=kw,
                    )
    return None


def find_passwordless_entry_button(
    elements: Sequence[UIElement],
    *,
    window_title: str = "",
) -> UIElement | None:
    """Return a clickable passwordless one-click entry button ONLY when no handoff gate is present."""
    if detect_human_handoff_gate(window_title=window_title, elements=elements) is not None:
        return None
    return _find_raw_passwordless_button(elements)


def detect_transition_loading(
    elements: Sequence[UIElement],
    *,
    window_title: str = "",
) -> str:
    """Pure read-only detector for transient login/splash loading windows.

    Returns the matched transition loading keyword if present in window title or
    visible UIA element name/value, otherwise returns "".
    """
    texts: list[str] = []
    if window_title:
        texts.append(window_title)
    for el in elements:
        if el.name:
            texts.append(el.name)
        if el.value:
            texts.append(el.value)
    for raw in texts:
        low = raw.lower()
        for kw in TRANSITION_LOADING_KEYWORDS:
            if kw.lower() in low:
                return kw
    return ""


def _is_chat_or_form_submit_key(action: dict[str, Any]) -> str:
    atype = str(action.get("type", "") or "").strip().lower()
    if atype == "key":
        k = str(action.get("key", "") or "").strip().lower()
        if k in ("enter", "return"):
            return "key:enter"
    elif atype == "hotkey":
        raw_keys = action.get("keys") or []
        norm = {str(k).strip().lower() for k in raw_keys}
        if ("enter" in norm or "return" in norm) and (
            "ctrl" in norm or "control" in norm or "alt" in norm or len(norm) == 1
        ):
            return "hotkey:" + "+".join(sorted(norm))
        if norm == {"alt", "s"}:
            return "hotkey:alt+s"
    return ""


def evaluate_action(
    action: dict[str, Any],
    *,
    target_element: UIElement | None = None,
    window_title: str = "",
    elements: Sequence[UIElement] = (),
    in_chat_or_form_input: bool = False,
    action_intent: str = "",
) -> GuardrailVerdict:
    """Classify a proposed action into GREEN_LIGHT / RED_LIGHT / HUMAN_HANDOFF_GATE."""
    # Priority 1: Hard compliance / CAPTCHA / login / exam gate
    handoff = detect_human_handoff_gate(window_title=window_title, elements=elements)
    if handoff is not None:
        return handoff

    # Priority 2: Destructive shell commands
    atype = str(action.get("type", "") or "").strip().lower()
    cmd_text = str(action.get("command", "") or action.get("cmd", "") or "")
    if atype in ("shell", "exec", "command") or cmd_text:
        m = RED_LIGHT_SHELL_PATTERN.search(cmd_text or action_intent)
        if m:
            return GuardrailVerdict(
                level=RiskLevel.RED_LIGHT,
                reason=f"高危删除/破坏性命令命中红灯护栏（`{m.group(0)}`），必须经主人飞书卡片确认。",
                matched_rule="destructive_shell_command",
                matched_keyword=m.group(0),
            )

    # Pure draft-filling / read-only navigation actions never trigger RED_LIGHT
    # (prevents false positives when pasted essay/draft text mentions words like "提交" or "删除")
    if atype in (
        "paste_text",
        "paste_image",
        "paste_files",
        "clear_input",
        "set_volume",
        "scroll",
        "wait",
        "move",
        "capture_window",
    ):
        return GuardrailVerdict(
            level=RiskLevel.GREEN_LIGHT,
            reason=f"绿灯安全动作（{atype} 不触发最终提交）。",
            matched_rule="green_non_commit_action",
            target_element=target_element,
        )

    # Priority 3: Enter / Ctrl+Enter / Alt+S inside chat or form input state
    if in_chat_or_form_input:
        key_hit = _is_chat_or_form_submit_key(action)
        if key_hit:
            return GuardrailVerdict(
                level=RiskLevel.RED_LIGHT,
                reason=f"处于聊天/表单输入态，拦截提交快捷键（{key_hit}），必须先推红框确认卡。",
                matched_rule="enter_in_chat_or_form",
                matched_keyword=key_hit,
                target_element=target_element,
            )

    # Priority 4: Target UI element name/value or declared action intent matches RED_LIGHT keywords
    candidates: list[tuple[str, str]] = []
    if target_element is not None:
        candidates.append(("element.name", target_element.name))
        candidates.append(("element.value", target_element.value))
    if action.get("target_name"):
        candidates.append(("action.target_name", str(action["target_name"])))
    if action_intent:
        candidates.append(("action_intent", action_intent))

    for src, txt in candidates:
        kw = _match_red_light_keyword(txt)
        if kw:
            return GuardrailVerdict(
                level=RiskLevel.RED_LIGHT,
                reason=f"高风险提交/发送/删除/支付动作命中红灯规则（{src} 命中「{kw}」），需主人飞书确认。",
                matched_rule="red_light_keyword",
                matched_keyword=kw,
                target_element=target_element,
            )

    return GuardrailVerdict(
        level=RiskLevel.GREEN_LIGHT,
        reason="绿灯安全动作，允许自动执行。",
        matched_rule="green_default",
        target_element=target_element,
    )


def capture_red_box_preview(
    core: DeskCore,
    target_hwnd: int,
    target_element: UIElement | None = None,
    *,
    quality: int = 82,
) -> bytes:
    """Capture JPEG preview of target window with a bold red SoM highlight on the target button."""
    boxes = [target_element.to_som_box("red")] if target_element is not None else None
    cap = core.capture_screen(target_hwnd=target_hwnd, boxes=boxes, fmt="jpeg", quality=quality)
    return cap.data


def _find_best_commit_button(
    snapshot: UIASnapshot,
    expected_button_name: str,
) -> UIElement | None:
    if not expected_button_name:
        return None
    exact = snapshot.find_by_name(expected_button_name, role="Button", exact=True)
    if exact is not None:
        return exact
    partial = snapshot.find_by_name(expected_button_name, role="Button", exact=False)
    if partial is not None:
        return partial
    return snapshot.find_by_name(expected_button_name, exact=False)


def verify_before_commit(
    core: DeskCore,
    target_hwnd: int,
    *,
    expected_title_substr: str | None = None,
    expected_recipient: str | None = None,
    original_window_title: str | None = None,
    expected_button_name: str | None = None,
) -> CommitCheckResult:
    """Re-focus target HWND and re-verify title, recipient, compliance gate, and button coords.

    Must be called AFTER approval and AFTER re-acquiring DesktopSeatLock to prevent
    misdelivery if the user or an OS notification switched chats/windows mid-approval.
    """
    try:
        core.focus_window(target_hwnd, wait_settled_ms=0)
        snap = core.uia_snapshot(target_hwnd, max_elements=80)
    except Exception as exc:
        return CommitCheckResult(
            ok=False,
            reason=f"审批恢复后无法访问目标窗口 hwnd={target_hwnd}（窗口可能已关闭）：{exc}",
        )

    # 1. Re-check compliance handoff gate (e.g. session expired or CAPTCHA appeared while waiting)
    handoff = detect_human_handoff_gate(window_title=snap.window_title, elements=snap.elements)
    if handoff is not None:
        return CommitCheckResult(
            ok=False,
            reason=handoff.reason,
            refreshed_snapshot=snap,
            handoff_verdict=handoff,
        )

    # 2. Verify window title invariant
    if expected_title_substr and expected_title_substr not in snap.window_title:
        return CommitCheckResult(
            ok=False,
            reason=(
                f"二次防串台拦截：窗口标题已变更！期望包含「{expected_title_substr}」，"
                f"当前实际为「{snap.window_title}」，已拒止本次提交/发送。"
            ),
            refreshed_snapshot=snap,
        )

    # 3. Verify IM recipient invariant (checks window title & visible header elements)
    if expected_recipient:
        in_title = expected_recipient in snap.window_title
        title_drifted = bool(original_window_title) and (snap.window_title != original_window_title)
        header_match = any(
            (expected_recipient in el.name or expected_recipient in el.value)
            for el in snap.elements
            if el.role in ("Text", "Edit", "Document", "Custom", "TitleBar")
        )
        # If the original title explicitly contained the recipient and the title changed away from it,
        # reject immediately even if the old name still appears somewhere in a sidebar list!
        if original_window_title and (expected_recipient in original_window_title) and not in_title:
            return CommitCheckResult(
                ok=False,
                reason=(
                    f"防错发串台拦截：当前聊天对象已切换！审批前为「{original_window_title}」，"
                    f"恢复后变为「{snap.window_title}」（不再匹配收件人「{expected_recipient}」），"
                    "已 100% 拒止发送！"
                ),
                refreshed_snapshot=snap,
            )
        if not in_title and not header_match:
            return CommitCheckResult(
                ok=False,
                reason=(
                    f"防错发串台拦截：当前窗口「{snap.window_title}」及界面标题栏中未找到"
                    f"目标收件人「{expected_recipient}」（title_drifted={title_drifted}），已拒止发送！"
                ),
                refreshed_snapshot=snap,
            )

    # 4. Re-resolve commit button coordinates from fresh UIA snapshot
    fresh_btn: UIElement | None = None
    if expected_button_name:
        fresh_btn = _find_best_commit_button(snap, expected_button_name)
        if fresh_btn is None:
            return CommitCheckResult(
                ok=False,
                reason=(
                    f"二次校验拦截：窗口「{snap.window_title}」当前快照中未找到目标按钮"
                    f"「{expected_button_name}」，拒绝盲点过期坐标。"
                ),
                refreshed_snapshot=snap,
            )

    return CommitCheckResult(
        ok=True,
        reason="二次防串台校验通过，窗口标题、收件人与目标按钮均已实时核验。",
        refreshed_snapshot=snap,
        refreshed_button=fresh_btn,
    )


async def verify_before_commit_async(
    core: DeskCore,
    target_hwnd: int,
    *,
    expected_title_substr: str | None = None,
    expected_recipient: str | None = None,
    original_window_title: str | None = None,
    expected_button_name: str | None = None,
) -> CommitCheckResult:
    return await asyncio.to_thread(
        verify_before_commit,
        core,
        target_hwnd,
        expected_title_substr=expected_title_substr,
        expected_recipient=expected_recipient,
        original_window_title=original_window_title,
        expected_button_name=expected_button_name,
    )
