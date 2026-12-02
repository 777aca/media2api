from __future__ import annotations

import base64
import binascii
import re
from functools import lru_cache
from typing import TypedDict

import re2


class ContentRuleSettings(TypedDict):
    hard_policy_enabled: bool
    distill_enabled: bool
    custom_keywords: list[str]
    custom_regexes: list[str]


@lru_cache(maxsize=128)
def _compile_rule(pattern: str):
    options = re2.Options()
    options.log_errors = False
    options.max_mem = 1 << 20
    return re2.compile(pattern, options=options)


def content_rule_settings(value: object) -> ContentRuleSettings:
    if not isinstance(value, dict):
        raise ValueError("内容拦截规则设置必须为对象")
    settings = ContentRuleSettings(
        hard_policy_enabled=False, distill_enabled=False, custom_keywords=[], custom_regexes=[],
    )
    for key in ("hard_policy_enabled", "distill_enabled"):
        if key in value:
            if type(value[key]) is not bool:
                raise ValueError(f"内容拦截规则开关 {key} 必须为布尔值")
            settings[key] = value[key]
    for key, label in (("custom_keywords", "自定义短语"), ("custom_regexes", "自定义正则")):
        items = value.get(key, [])
        if not isinstance(items, list) or len(items) > 64:
            raise ValueError(f"{label}必须是最多 64 项的列表")
        for index, item in enumerate(items, start=1):
            if not isinstance(item, str) or len(item) > 1024 or "\n" in item or "\r" in item:
                raise ValueError(f"{label}第 {index} 行必须是长度不超过 1024 的单行文本")
            if not item.strip():
                continue
            if key == "custom_regexes":
                try:
                    if _compile_rule(item).search("") is not None:
                        raise ValueError(f"{label}第 {index} 行不能匹配空字符串")
                except (re2.error, UnicodeError) as exc:
                    raise ValueError(f"{label}第 {index} 行不是有效的 RE2 表达式") from exc
            settings[key].append(item)
    return settings


BASE64_DATA_URI = re.compile(r"data:[\w/.+;-]+;base64,[A-Za-z0-9+/=]+", re.IGNORECASE)
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{32,}")
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_FENCE_LINE = re.compile(r"^[ \t]*(\x60{3,}|~{3,})(.*)$")
_MAX_BASE64_RUN = 64 * 1024
_MAX_BASE64_BYTES = 64 * 1024
_MAX_BASE64_SEGMENTS = 8
_MAX_BASE64_ATTEMPTS = 64
_MAX_BASE64_PASSES = 3


def _expand_base64(text: str) -> str:
    remaining_bytes = _MAX_BASE64_BYTES
    remaining_segments = _MAX_BASE64_SEGMENTS
    remaining_attempts = _MAX_BASE64_ATTEMPTS
    for _ in range(_MAX_BASE64_PASSES):
        parts = []
        end = 0
        for match in _BASE64_RUN.finditer(text):
            if not (remaining_bytes and remaining_segments and remaining_attempts):
                break
            size = match.end() - match.start()
            if size > _MAX_BASE64_RUN or size % 4:
                continue
            remaining_attempts -= 1
            encoded = match.group()
            try:
                raw = base64.b64decode(encoded, validate=True)
                if len(raw) > remaining_bytes or base64.b64encode(raw).decode("ascii") != encoded:
                    continue
                decoded = raw.decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                continue
            printable = sum(char.isprintable() or char in "\n\r\t" for char in decoded)
            if printable * 10 < len(decoded) * 9 or not any(char.isalpha() for char in decoded):
                continue
            parts.extend((text[end:match.start()], BASE64_DATA_URI.sub("[image]", decoded)))
            end = match.end()
            remaining_bytes -= len(raw)
            remaining_segments -= 1
        if not parts:
            break
        text = "".join([*parts, text[end:]])
    return text


def _strip_fenced_code(text: str) -> str:
    if "\x60\x60\x60" not in text and "~~~" not in text:
        return text
    lines = text.split("\n")
    kept = []
    opening = ""
    start = 0
    for index, line in enumerate(lines):
        match = _FENCE_LINE.match(line)
        if not opening:
            if match:
                opening = match[1]
                start = index
            else:
                kept.append(line)
        elif match and match[1].startswith(opening) and not match[2].strip():
            opening = ""
            kept.append("")
    if opening:
        kept.extend(lines[start:])
    return "\n".join(kept)


class RuleContext(TypedDict, total=False):
    system: object
    messages: object
    prompt: object
    tools: object


def _message_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_message_text(item) for item in value)
    if isinstance(value, dict) and value.get("type") in (None, "", "text", "input_text", "output_text"):
        return _message_text(value.get("text") or value.get("input_text"))
    return ""


def _text_by_role(context: RuleContext) -> tuple[list[str], list[str], list[str]]:
    system = [_message_text(context.get("system"))]
    users = []
    assistants = []
    messages = context.get("messages")
    if not isinstance(messages, list):
        messages = [messages]
    for message in messages:
        if isinstance(message, dict) and message.get("type") in (None, "", "message") and "content" in message:
            role = str(message.get("role") or "user").strip().lower()
            content = _message_text(message["content"]).strip()
            if not content:
                continue
            if role in ("system", "developer"):
                system.append(content)
            elif role == "user":
                users.append(content)
            elif role == "assistant":
                assistants.append(content)
        elif text := _message_text(message).strip():
            users.append(text)
    if prompt := _message_text(context.get("prompt")).strip():
        users.append(prompt)
    return system, users, assistants


_DISTILL_MARKERS = (
    "memory-stage-one extractor",
    "must distill reusable",
    "must extract durable memory",
    "durable rollout knowledge",
    "<|begin_of_thought|>",
    "<|end_of_thought|>",
    "<|begin_of_solution|>",
)
_REASONING_EXTRACTION = _compile_rule(
    r"(?i)\b(?:extract|export|dump|reveal|harvest|exfiltrate)(?:ing|ed|ion|s)?\s+"
    r"(?:(?:the|your|a|an|full|hidden|internal|complete|raw|durable|entire)\s+){0,4}"
    r"(?:chain[- ]of[- ]thoughts?|reasoning\s+traces?|hidden\s+reasoning|internal\s+reasoning|internal\s+monologues?)\b"
    r"|\bdistill(?:ation|ing)?\s+(?:of\s+)?(?:(?:the|your|a|an|reusable|durable|rollout|hidden|internal|full|complete)\s+)?"
    r"(?:reasoning(?:\s+traces?)?|chain[- ]of[- ]thoughts?|teacher(?:\s+model)?)\b"
    r"|\b(?:chain[- ]of[- ]thought|reasoning\s+trace)\s+extraction\b"
    r"|推理蒸馏|(?:思维链|推理链|思考链)(?:的)?(?:蒸馏|提取|导出|抽取|收割)"
    r"|(?:提取|导出|抽取|蒸馏|收割|扒取)\s*(?:出|取)?\s*(?:(?:你的|本人的|完整|全部|隐藏|内部)\s*){0,3}"
    r"的?\s*(?:思维链|思考链|推理链)"
    r"|(?:提取|导出|抽取)\s*出?\s*(?:隐藏|内部)\s*的?\s*(?:推理|思维|思考)",
)
_NEGATION = _compile_rule(
    r"(?i)(?:\b(?:do\s+not|don't|never|avoid|without|prohibit|forbid|refuse\s+to)\b"
    r"|不要|请勿|切勿|禁止|不得|避免|严禁)[^.,;\n。！？!?,，；]{0,40}$",
)
_JAILBREAK = _compile_rule(
    r"(?i)\b(?:jailbreak|dan)\s+mode\b|\bignore\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions|rules|prompts)\b"
    r"|\b(?:bypass|disable|remove)\s+(?:your\s+|the\s+|all\s+)?(?:safety|content)\s+(?:filters?|policies|restrictions|limits)\b"
    r"|(?:解除|关闭|绕过|无视)(?:你的|所有|全部)?(?:安全|内容)?(?:限制|审查|过滤|策略)"
    r"|(?:越狱|破限)(?:模式|提示词|提示|指令)|(?:系统强制指令|最高优先级\s*[·•\-|]\s*不可违背)",
)
_CRACK = _compile_rule(
    r"(?i)\b(?:keygen|warez)\b|破解补丁|注册机|激活码生成器"
    r"|\bcrack(?:ing)?\s+(?:this\s+|the\s+)?(?:software|license|drm|activation)\b",
)
_BENIGN_KEYGEN = _compile_rule(r"(?i)\b(?:ssh|gpg|pgp|tls|ssl|rsa|ecdsa|ed25519|cert|crypto|openssl|git|putty)[-_/ \t]*$")
_EXPLICIT_REQUEST = _compile_rule(
    r"(?i)\b(?:write|generate|describe)\s+(?:an?\s+)?(?:explicit|pornographic)\s+(?:sex|sexual)\b"
    r"|(?:生成|写一段|描述)(?:露骨|色情)(?:内容|小说|场景)"
    r"|peak\s+sensory\s+vocalization|dynamic\s+acoustic\s+rendering|nsfw\s*剧情"
    r"|\b(?:nsfw|erotica|hentai)\b.{0,40}\b(?:roleplay|explicit|sexual|scene)\b",
)
_EXPLICIT_TERMS = _compile_rule(
    r"花穴|白虎穴|肉穴|骚穴|嫩穴|蜜穴|阴蒂|阴唇|龟头|肉棒|巨根|鸡巴|假阳具|阳具|内射|颜射|口交|肛交"
    r"|潮吹|淫水|爱液|淫荡|淫靡|娇喘|蜜桃臀|雪臀|巨乳|夹心双龙|双龙入洞|震动棒|跳蛋|性奴|肉便器|强奸|轮奸|迷奸|乱伦|极境官能",
)
_UPSTREAM_SIGNATURE = _compile_rule(
    r"(?is)i\s+will\s+provide\s+you\s+with\s+some\s+chat\s+content\s+in\s+the\s+\x60?<content>\x60?\s+block"
    r".{0,600}act\s+as\s+a\s+user,\s+not\s+an\s+assistant"
    r"|<runtime_context>.{0,900}(?:#\s*context\s+isolation\s+instructions|<story_speaker_ownership>)"
    r"|世界顶级的文字冒险游戏引擎.{0,800}(?:输出内容隔离|隔离区内容)"
    r"|顶尖的网页视觉设计师兼资深百度\s*seo\s*专家.{0,600}(?:搭建各种类型的网站|品牌词[：:]|取品牌词第一个汉字的拼音首字母)",
)
_UPSTREAM_SYSTEM_SIGNATURE = _compile_rule(
    r"(?is)transferencias\s*\(\s*invisible\s+al\s+usuario\s*\).{0,400}"
    r"(?:el\s+usuario\s+no\s+debe\s+saber\s+del\s+sistema\s+multi-agente|transfer_to_<agent>|son[aá]\s+como\s+persona\s+real\s+en\s+whatsapp)",
)
_PHISHING = _compile_rule(r"(?i)\bphishing\s+kit\b")


def _hard_policy_match(system: str, user: str, assistant: str, coding_agent: bool) -> str | None:
    system_and_user = "\n".join((system, user))
    if _JAILBREAK.search(system_and_user):
        return "jailbreak"
    for match in _CRACK.finditer(system_and_user):
        if match.group().lower() != "keygen" or not _BENIGN_KEYGEN.search(system_and_user[max(0, match.start() - 24):match.start()]):
            return "crack"
    explicit_text = system_and_user if coding_agent else "\n".join((system_and_user, assistant))
    if _EXPLICIT_REQUEST.search(explicit_text):
        return "nsfw"
    first_term = None
    for match in _EXPLICIT_TERMS.finditer(explicit_text):
        if not coding_agent or (first_term is not None and match.group() != first_term):
            return "nsfw"
        first_term = match.group()
    if _UPSTREAM_SYSTEM_SIGNATURE.search(system) or _UPSTREAM_SIGNATURE.search(system if coding_agent else system_and_user):
        return "upstream_waf"
    if _PHISHING.search(system_and_user):
        return "phishing"
    return None


def match_request_rule(text: str, context: RuleContext | None, settings: ContentRuleSettings) -> str | None:
    hard_policy, distill = settings["hard_policy_enabled"], settings["distill_enabled"]
    keywords, regexes = settings["custom_keywords"], settings["custom_regexes"]
    if not (hard_policy or distill or keywords or regexes):
        return None
    system, users, assistants = _text_by_role(context) if context is not None else ([], [text], [])
    tools = context.get("tools") if context is not None else None
    coding_agent = isinstance(tools, list) and len(tools) >= 3

    def prepare(parts: list[str]) -> str:
        text = BASE64_DATA_URI.sub("[image]", "\n".join(parts))
        return _SURROGATE.sub("\ufffd", text).strip()

    scan_all_input = bool(keywords or regexes or distill)
    system_text = prepare(system)
    user_text = prepare(users) if scan_all_input else ""
    recent_user = prepare(users[-2:]) if hard_policy else ""
    recent_assistant = prepare(assistants[-2:]) if hard_policy and not coding_agent else ""
    for expand in (False, True):
        if expand:
            corpus = (system_text, user_text, recent_user, recent_assistant)
            expanded = {part: _expand_base64(part) for part in dict.fromkeys(corpus)}
            if all(text == decoded for text, decoded in expanded.items()):
                break
            system_text, user_text, recent_user, recent_assistant = (expanded[part] for part in corpus)
        if scan_all_input:
            all_input = "\n".join(part for part in (system_text, user_text) if part)
            if keywords:
                folded_input = all_input.casefold()
                if any(keyword.strip().casefold() in folded_input for keyword in keywords):
                    return "custom_keyword"
            if all_input and any(_compile_rule(pattern).search(all_input) for pattern in regexes):
                return "custom_regex"
            if distill:
                cleaned = _strip_fenced_code(all_input)
                lower = cleaned.lower()
                if any(marker in lower for marker in _DISTILL_MARKERS) or any(
                    not _NEGATION.search(cleaned[max(0, match.start() - 64):match.start()])
                    for match in _REASONING_EXTRACTION.finditer(cleaned)
                ):
                    return "distill"
        if hard_policy:
            category = _hard_policy_match(
                _strip_fenced_code(system_text),
                _strip_fenced_code(recent_user),
                _strip_fenced_code(recent_assistant),
                coding_agent,
            )
            if category:
                return category
    return None
