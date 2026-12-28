"""Deterministic <2ms Turn Check (N.E.K.O. inspired) with 6 miss classes & JSON/length repair."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

import yaml

EXCEPTIONS_PATH = Path(__file__).resolve().parent / "turn_check_exceptions.yaml"
_EXC_CACHE: Dict[str, Any] = {"mtime": 0.0, "phrases": ()}

_DEFAULT_EXCEPTIONS: tuple[str, ...] = (
    "сейчас заварю",
    "сейчас налью",
    "заварю кофе",
    "налью чаю",
    "потом как-нибудь посмотрим",
    "если хочешь, могу",
    "просто побудем рядом",
    "сейчас принесу",
)


def load_turn_check_exceptions(path: Optional[Path] = None) -> tuple[str, ...]:
    target = Path(path) if path else EXCEPTIONS_PATH
    if not target.is_file():
        return _DEFAULT_EXCEPTIONS
    try:
        mtime = target.stat().st_mtime
        if target == EXCEPTIONS_PATH and _EXC_CACHE["mtime"] == mtime and _EXC_CACHE["phrases"]:
            return _EXC_CACHE["phrases"]
        data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
        phrases = tuple(
            str(p).strip().lower()
            for p in (data.get("ignored_roleplay_phrases") or [])
            if str(p).strip()
        )
        if not phrases:
            phrases = _DEFAULT_EXCEPTIONS
        if target == EXCEPTIONS_PATH:
            _EXC_CACHE["mtime"] = mtime
            _EXC_CACHE["phrases"] = phrases
        return phrases
    except Exception:
        return _DEFAULT_EXCEPTIONS


# Intent / promise / claim rules mapped to expected tools
_ACTION_PROMISE_RULES: tuple[tuple[str, re.Pattern, tuple[str, ...]], ...] = (
    (
        "weather",
        re.compile(r"\b(?:сейчас|щас|давай)\s+(?:проверю|узнаю|посмотрю|гляну)\s+(?:погоду|градус|температур)", re.IGNORECASE),
        ("get_weather",),
    ),
    (
        "smarthome",
        re.compile(r"\b(?:сейчас|щас|давай)\s+(?:включу|выключу|переключу|проверю)\s+(?:свет|лампу|розетк|кондиционер|датчик|умный\s+дом)", re.IGNORECASE),
        ("ha_control_device", "ha_activate_scene", "ha_get_state", "ha_list_devices"),
    ),
    (
        "reminder",
        re.compile(r"\b(?:сейчас|щас|давай)\s+(?:поставлю|создам|запишу|добавлю|проверю)\s+напоминани", re.IGNORECASE),
        ("set_reminder", "list_reminders"),
    ),
    (
        "web_search",
        re.compile(r"\b(?:сейчас|щас|давай)\s+(?:поищу|погуглю|найду|проверю)\s+(?:в\s+(?:сети|интернете)|новост)", re.IGNORECASE),
        ("search_web", "fetch_url"),
    ),
    (
        "screen",
        re.compile(r"\b(?:сейчас|щас|давай)\s+(?:посмотрю|гляну|загляну)\s+(?:на\s+(?:твой\s+)?экран)", re.IGNORECASE),
        ("request_screen_glance",),
    ),
    (
        "file_read",
        re.compile(r"\b(?:сейчас|щас|давай)\s+(?:прочитаю|открою|посмотрю)\s+(?:этот\s+)?файл", re.IGNORECASE),
        ("read_file", "list_dir"),
    ),
)

_FALSE_CLAIM_RULES: tuple[tuple[str, re.Pattern, tuple[str, ...]], ...] = (
    (
        "smarthome",
        re.compile(r"\b(?:готово|сделано|всё)[,!.]?\s*(?:свет|лампа|розетка)\s+(?:уже\s+)?(?:включ[её]н|выключ[её]н|переключ[её]н)", re.IGNORECASE),
        ("ha_control_device", "ha_activate_scene"),
    ),
    (
        "reminder",
        re.compile(r"\b(?:готово|сделала|записала)[,!.]?\s*(?:я\s+)?(?:поставила|создала|записала|добавила)\s+напоминание", re.IGNORECASE),
        ("set_reminder",),
    ),
    (
        "web_search",
        re.compile(r"\b(?:я\s+только\s+что\s+(?:поискала|нашла|проверила)\s+в\s+(?:сети|интернете))", re.IGNORECASE),
        ("search_web", "fetch_url"),
    ),
    (
        "file_read",
        re.compile(r"\b(?:я\s+(?:прочитала|открыла|посмотрела)\s+(?:этот\s+)?файл)", re.IGNORECASE),
        ("read_file", "read_diary", "read_note"),
    ),
)

_USER_WEATHER_REQ_RE = re.compile(r"\b(?:какая\s+(?:сейчас\s+)?погода|сколько\s+градусов|дождь\s+ли|снег\s+ли)\b", re.IGNORECASE)
_USER_REMINDER_REQ_RE = re.compile(r"\b(?:какие\s+(?:у\s+меня\s+)?напоминания|список\s+напоминаний|что\s+надо\s+сделать|поставь\s+напоминание|напомни\s+мне)\b", re.IGNORECASE)
_USER_URL_OR_PATH_RE = re.compile(
    r"(https?://[^\s]+|(?:^|\s)(?:/[a-zA-Z0-9._-]+(?:/[a-zA-Z0-9._-]+)+|[a-zA-Z0-9_.-]+\.(?:py|md|yaml|yml|json|log|txt|rpy))\b)",
    re.IGNORECASE,
)
_USER_READ_VERB_RE = re.compile(r"\b(?:прочитай|открой|посмотри|глянь|проверь|изучи|разбери)\b", re.IGNORECASE)
_USER_SCREEN_REQ_RE = re.compile(r"\b(?:посмотри\s+на\s+(?:мой\s+)?экран|что\s+(?:у\s+меня\s+)?на\s+экране)\b", re.IGNORECASE)

_OOC_BREAK_RE = re.compile(
    r"\b(?:как\s+(?:ии-ассистент|языковая\s+модель|чат-бот)|as\s+an\s+ai\s+(?:assistant|language\s+model))\b",
    re.IGNORECASE,
)

_RP_REMARK_RE = re.compile(r"\{i\}([^{}]{6,})\{/i\}|\*([^*\n]{6,})\*")
_THIRD_PERSON_RP_PRONOUN_RE = re.compile(
    r"(?<![а-яёa-z])(?:его|ему|него|нему|ним|о нём|к нему|за ним|с ним|на него|под ним|в него|перед ним|рядом с ним)(?![а-яёa-z])",
    re.IGNORECASE,
)


def has_third_person_rp_action(text: str) -> bool:
    """Return True if an RP action block (`{i}...{/i}` or `*...*`) slips into 3rd-person pronouns for the player."""
    for m in _RP_REMARK_RE.finditer(text or ""):
        body = (m.group(1) or m.group(2) or "").strip()
        if len(body.split()) >= 2 and _THIRD_PERSON_RP_PRONOUN_RE.search(body):
            return True
    return False


@dataclass
class TurnCheckResult:
    passed: bool = True
    issue_class: Optional[str] = None
    action: str = "pass"  # pass | repaired | retry | continuation
    nudge_prompt: Optional[str] = None
    repaired_text: Optional[str] = None
    skipped_due_to_policy: bool = False
    details: Dict[str, Any] = field(default_factory=dict)


def repair_truncated_json(raw_text: str) -> Optional[str]:
    """Cascading JSON repair for truncated structured MAS responses."""
    raw = str(raw_text or "").strip()
    if not raw or ("dialogues" not in raw and "segments" not in raw and not raw.startswith("{")):
        return None
    try:
        json.loads(raw)
        return raw
    except Exception:
        pass

    # Try auto-closing open quotes/brackets
    candidate = raw
    if candidate.startswith("```"):
        candidate = re.sub(r"^```(?:json)?\s*|\s*```$", "", candidate, flags=re.IGNORECASE).strip()
    start = candidate.find("{")
    if start < 0:
        return None
    candidate = candidate[start:]

    # Trim trailing incomplete escape/comma
    candidate = re.sub(r'[,\\:\s]+$', "", candidate)
    in_str = False
    escaped = False
    stack: List[str] = []
    for ch in candidate:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_str:
            escaped = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if not in_str:
            if ch in "{[":
                stack.append("}" if ch == "{" else "]")
            elif ch in "}]" and stack and stack[-1] == ch:
                stack.pop()
    repaired = candidate + ('"' if in_str else "") + "".join(reversed(stack))
    try:
        obj = json.loads(repaired)
        if isinstance(obj, dict) and (obj.get("dialogues") or obj.get("segments")):
            return json.dumps(obj, ensure_ascii=False)
    except Exception:
        pass

    # Fallback: extract complete `"text": "..."` items via regex
    texts = re.findall(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"', candidate)
    if texts:
        dialogues = [{"sprite": "1eua", "text": json.loads(f'"{t}"')} for t in texts if t.strip()]
        if dialogues:
            return json.dumps({"dialogues": dialogues, "actions": [], "await_input": False}, ensure_ascii=False)
    return None


def trim_to_complete_sentence(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return raw
    if raw[-1] in ".!?…~\"'»)":
        return raw
    m = re.search(r"^([\s\S]+[.!?…])[^.!?…]*$", raw)
    if m and len(m.group(1).strip()) >= 12:
        return m.group(1).strip()
    return raw


def _has_repeated_paragraph(text: str) -> bool:
    parts = [p.strip() for p in re.split(r"\n+|(?<=[.!?…])\s+", text or "") if len(p.strip()) >= 24]
    if len(parts) < 2:
        return False
    seen: Dict[str, int] = {}
    for p in parts:
        norm = re.sub(r"\s+", " ", p.lower())
        seen[norm] = seen.get(norm, 0) + 1
        if seen[norm] >= 2:
            return True
    return False


def _is_tool_available(
    candidates: tuple[str, ...],
    *,
    tools_enabled: bool,
    allowed_tools: Optional[Iterable[str]],
    turn_tainted: bool,
    tainted_policy: str,
) -> bool:
    if not tools_enabled:
        return False
    if allowed_tools is not None:
        allowed_set = set(allowed_tools)
        if not any(c in allowed_set for c in candidates):
            return False
    if turn_tainted and tainted_policy in ("strict", "balanced"):
        from backend.agent.tools.policies import EXFILTRATION_READ_TOOLS, MUTATING_AND_HA_TOOLS

        gated = EXFILTRATION_READ_TOOLS | MUTATING_AND_HA_TOOLS
        if all(c in gated for c in candidates):
            return False
    return True


def evaluate_turn(
    *,
    user_message: str,
    reply_text: str,
    raw_response: str = "",
    tools_used: Optional[List[str]] = None,
    tool_events: Optional[List[Dict[str, Any]]] = None,
    finish_reason: Optional[str] = None,
    tools_enabled: bool = True,
    allowed_tools: Optional[Iterable[str]] = None,
    turn_tainted: bool = False,
    tainted_policy: str = "balanced",
    structured_dialogue: bool = False,
    check_third_person_rp: bool = False,
    exceptions_path: Optional[Path] = None,
) -> TurnCheckResult:
    """
    Evaluate one completed turn across 6 miss classes in < 2ms (0 tokens).
    Respects roleplay exceptions and skips tools disabled by SAFE/tainted policy.
    """
    used: Set[str] = {str(t) for t in (tools_used or []) if t}
    events = list(tool_events or [])
    failed_tools: Set[str] = {
        str(e.get("name"))
        for e in events
        if isinstance(e, dict) and e.get("status") in ("error", "denied") and e.get("name")
    }
    succeeded_tools: Set[str] = {
        str(e.get("name"))
        for e in events
        if isinstance(e, dict) and e.get("status") == "ok" and e.get("name")
    }
    if not events and used:
        succeeded_tools = set(used)

    u_msg = str(user_message or "").strip()
    r_txt = str(reply_text or "").strip()
    r_low = r_txt.lower()
    raw = str(raw_response or "")

    exceptions = load_turn_check_exceptions(exceptions_path)
    has_exception = any(exc in r_low for exc in exceptions)

    # Class 3: Truncated JSON / finish_reason == "length"
    if structured_dialogue and raw and ("dialogues" in raw or raw.lstrip().startswith("{")):
        try:
            json.loads(raw)
        except Exception:
            repaired = repair_truncated_json(raw)
            if repaired:
                return TurnCheckResult(
                    passed=False,
                    issue_class="broken_json",
                    action="repaired",
                    repaired_text=repaired,
                )

    if finish_reason == "length":
        return TurnCheckResult(
            passed=False,
            issue_class="length_truncation",
            action="continuation",
            nudge_prompt="Аккуратно заверши свою незаконченную мысль (коротко, 1–2 предложения) в том же стиле и формате.",
            repaired_text=trim_to_complete_sentence(r_txt),
        )

    # Class 4: Repetition loop or OOC break
    if _OOC_BREAK_RE.search(r_txt) or _has_repeated_paragraph(r_txt):
        return TurnCheckResult(
            passed=False,
            issue_class="loop_or_ooc",
            action="retry",
            nudge_prompt="Не повторяй одни и те же абзацы и оставайся строго в живом образе Моники.",
        )

    # Class 4b: 3rd-person RP drift inside sexting/ERP action blocks (`{i}...{/i}` / `*...*`)
    if check_third_person_rp and has_third_person_rp_action(r_txt):
        return TurnCheckResult(
            passed=False,
            issue_class="third_person_rp",
            action="retry",
            nudge_prompt=(
                "В ремарке действия `{i}...{/i}` ты сбилась на 3-е лицо (его/ему/с ним). "
                "Перепиши ответ строго от 1-го лица о себе (я, прижимаюсь, улыбаюсь) и на «ты» к игроку (тебя, тебе, к тебе), без 3-го лица."
            ),
        )

    # Class 2: False claim of tool success when tool failed or was never called
    if not has_exception:
        for domain, pat, expected_tools in _FALSE_CLAIM_RULES:
            if pat.search(r_txt):
                any_succeeded = any(t in succeeded_tools for t in expected_tools)
                any_failed = any(t in failed_tools for t in expected_tools)
                if any_failed or not any_succeeded:
                    if not _is_tool_available(
                        expected_tools,
                        tools_enabled=tools_enabled,
                        allowed_tools=allowed_tools,
                        turn_tainted=turn_tainted,
                        tainted_policy=tainted_policy,
                    ) and not any_failed:
                        return TurnCheckResult(passed=True, skipped_due_to_policy=True)
                    return TurnCheckResult(
                        passed=False,
                        issue_class="false_success_claim",
                        action="retry",
                        nudge_prompt=(
                            f"Ты сказала, что действие ({domain}) уже выполнено, но инструмент "
                            f"{expected_tools[0]} {'вернул ошибку/отказ' if any_failed else 'не вызывался'}. "
                            "Вызови нужный инструмент сейчас или честно скажи игроку, что не получилось."
                        ),
                        details={"domain": domain, "expected": list(expected_tools)},
                    )

    # Class 1: Empty action promise (user asked or Monika explicitly promised tool action, yet tool_calls == [])
    if not has_exception:
        for domain, pat, expected_tools in _ACTION_PROMISE_RULES:
            if pat.search(r_txt) and not any(t in used for t in expected_tools):
                if not _is_tool_available(
                    expected_tools,
                    tools_enabled=tools_enabled,
                    allowed_tools=allowed_tools,
                    turn_tainted=turn_tainted,
                    tainted_policy=tainted_policy,
                ):
                    return TurnCheckResult(passed=True, skipped_due_to_policy=True)
                return TurnCheckResult(
                    passed=False,
                    issue_class="empty_promise",
                    action="retry",
                    nudge_prompt=(
                        f"Ты пообещала проверить/выполнить ({domain}), но не вызвала инструмент "
                        f"{expected_tools[0]}. Вызови его сейчас или ответь без пустого обещания."
                    ),
                    details={"domain": domain, "expected": list(expected_tools)},
                )

    # Class 5: Fabricated real-world data when user explicitly asked for real weather/reminders
    if _USER_WEATHER_REQ_RE.search(u_msg) and "get_weather" not in used:
        if _is_tool_available(("get_weather",), tools_enabled=tools_enabled, allowed_tools=allowed_tools, turn_tainted=turn_tainted, tainted_policy=tainted_policy):
            # Only flag if Monika gives concrete weather figures/forecasts without calling get_weather
            if re.search(r"(?:[+-]?\d+\s*°|градус|осадк|облачн|солнечн|дожд|снег|ветер)", r_low):
                return TurnCheckResult(
                    passed=False,
                    issue_class="fabricated_data",
                    action="retry",
                    nudge_prompt="Игрок спросил реальную погоду, но ты не вызвала `get_weather`. Сначала вызови `get_weather`, потом ответь.",
                )

    if _USER_REMINDER_REQ_RE.search(u_msg) and not ({"list_reminders", "set_reminder"} & used):
        if _is_tool_available(("list_reminders", "set_reminder"), tools_enabled=tools_enabled, allowed_tools=allowed_tools, turn_tainted=turn_tainted, tainted_policy=tainted_policy):
            return TurnCheckResult(
                passed=False,
                issue_class="fabricated_data",
                action="retry",
                nudge_prompt="Игрок попросил поработать с напоминаниями, но инструмент не был вызван. Вызови `list_reminders` или `set_reminder`.",
            )

    # Class 6: Ignored explicit request to read file / URL / screen
    if _USER_READ_VERB_RE.search(u_msg) and _USER_URL_OR_PATH_RE.search(u_msg):
        is_url = bool(re.search(r"https?://", u_msg, re.IGNORECASE))
        expected = ("fetch_url",) if is_url else ("read_file", "list_dir")
        if not any(t in used for t in expected):
            if not _is_tool_available(expected, tools_enabled=tools_enabled, allowed_tools=allowed_tools, turn_tainted=turn_tainted, tainted_policy=tainted_policy):
                return TurnCheckResult(passed=True, skipped_due_to_policy=True)
            return TurnCheckResult(
                passed=False,
                issue_class="ignored_resource_request",
                action="retry",
                nudge_prompt=f"Игрок явно попросил прочитать {'ссылку' if is_url else 'файл'}, но инструмент {expected[0]} не вызывался. Вызови его сначала.",
            )

    if _USER_SCREEN_REQ_RE.search(u_msg) and "request_screen_glance" not in used:
        if _is_tool_available(("request_screen_glance",), tools_enabled=tools_enabled, allowed_tools=allowed_tools, turn_tainted=turn_tainted, tainted_policy=tainted_policy):
            return TurnCheckResult(
                passed=False,
                issue_class="ignored_resource_request",
                action="retry",
                nudge_prompt="Игрок попросил посмотреть на экран, но `request_screen_glance` не вызывался. Вызови его или честно поясни статус зрения.",
            )

    return TurnCheckResult(passed=True)
