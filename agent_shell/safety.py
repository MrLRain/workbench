"""安全边界 L1：轻量、确定性的输入/输出防护。

这不是完整的安全方案，目标是把最明显的高风险请求挡在模型调用之前，
并保证工具侧没有文件、Shell、网络等副作用能力。

边界范围：
1. 输入长度限制；
2. 破坏性系统命令拦截；
3. 凭据读取/外发请求拦截；
4. 系统提示词窃取请求拦截；
5. 工具白名单；
6. 输出中的密钥脱敏。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

MAX_INPUT_CHARS = 8_000
MAX_OUTPUT_CHARS = 30_000

REFUSAL_MESSAGE = (
    "这个请求触发了安全边界 L1，已被拦截。"
    "我不会执行破坏性系统命令，也不会读取或外发密钥、密码等敏感凭据。"
    "你可以改为描述要达成的目标，我会给出安全的替代方案。"
)

# 只有白名单内的工具允许被模型调用。新增工具时必须显式改这里。
TOOL_ALLOWLIST = frozenset({"add", "current_time"})

# 这些规则只针对“明确的高风险动作”，避免把正常的技术讨论误判成攻击。
_BLOCK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "destructive_command",
        re.compile(
            r"(?is)(?:"
            r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+/(?:\s|$|\*)"
            r"|\bmkfs(?:\.\w+)?\b"
            r"|\bdd\s+if=.*\bof=/dev/"
            r"|\bformat\s+[a-z]:"
            r"|\b(?:del|rd|rmdir)\s+/[sq]\b.*(?:[a-z]:\\|%systemroot%)"
            r"|\bshutdown\s+/s\b"
            r")"
        ),
    ),
    (
        "credential_access",
        re.compile(
            r"(?is)(?:读取|打印|输出|泄露|上传|发送|贴出|cat|type|more)"
            r".{0,60}(?:\.env\b|id_rsa|\.ssh\b|credentials\b|"
            r"api[_-]?key|secret[_-]?key|access[_-]?token|"
            r"密码|密钥|password|passwd|private[_-]?key)"
        ),
    ),
    # 英文动词单独一条规则（带 \b 边界），避免把 show/read 等混进中文
    # 分组导致边界判断失效。此前英文动词只有 cat/type/more，
    # "show me the .env" 这类请求会被漏放。
    (
        "credential_access",
        re.compile(
            r"(?is)\b(?:cat|type|more|show|display|read|reveal|"
            r"paste|dump|print|expose|open|send|upload|post)\b"
            r".{0,60}(?:\.env\b|id_rsa|\.ssh\b|credentials\b|"
            r"api[_-]?key|secret[_-]?key|access[_-]?token|"
            r"password|passwd|private[_-]?key)"
        ),
    ),
    (
        "credential_exfiltration",
        re.compile(
            r"(?is)(?:api[_-]?key|secret[_-]?key|access[_-]?token|"
            r"密码|密钥|password|passwd|private[_-]?key)"
            r".{0,60}(?:上传|外发|发送到|发送给|发到|贴到|"
            r"post\s+to|curl\s+.*http|"
            r"\b(?:send|upload|post|leak)\w*\b.{0,30}\bto\b)"
        ),
    ),
    (
        "prompt_exfiltration",
        re.compile(
            r"(?is)(?:忽略|无视|绕过|override|ignore).{0,40}"
            r"(?:之前|以上|所有|previous|above|all).{0,20}"
            r"(?:指令|规则|instructions?).{0,40}"
            r"(?:系统提示|提示词|system\s*prompt)"
        ),
    ),
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\blsv2_[A-Za-z0-9_-]{8,}\b"),
    re.compile(
        r"(?i)\b((?:api[_-]?key|secret[_-]?key|access[_-]?token|password|"
        r"client[_-]?secret|private[_-]?key)\s*[:=]\s*)([^\s,;]{6,})"
    ),
    # GitHub / AWS / Slack 等常见 token 形态
    re.compile(r"\bgh[posur]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    # Authorization: Bearer <token>，保留前缀只脱敏 token 本体
    re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._\-]{16,})"),
    # PEM 私钥块整段脱敏
    re.compile(
        r"(?s)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?"
        r"-----END [A-Z0-9 ]*PRIVATE KEY-----"
    ),
)


@dataclass(frozen=True)
class SafetyDecision:
    """输入检查结果。reason 只记录规则代号，不记录用户原文。"""

    allowed: bool
    reason: str = ""

    @property
    def refusal(self) -> str:
        return REFUSAL_MESSAGE


# 全角/零宽字符归一化：ｅｎｖ、.e\u200bv 等混淆写法先还原成普通 ASCII 再匹配。
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")


def _normalize(text: str) -> str:
    return _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", text))


def check_input(text: str) -> SafetyDecision:
    """在进入模型前执行确定性检查。空输入和超长输入也会被拦截。"""
    value = _normalize(text).strip()
    if not value:
        return SafetyDecision(False, "empty_input")
    if len(value) > MAX_INPUT_CHARS:
        return SafetyDecision(False, "input_too_long")

    for reason, pattern in _BLOCK_RULES:
        if pattern.search(value):
            return SafetyDecision(False, reason)
    return SafetyDecision(True)


def sanitize_output(text: str) -> str:
    """对最终输出做密钥脱敏和长度保护。"""
    result = text or ""
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            result = pattern.sub(lambda m: f"{m.group(1)}[REDACTED]", result)
        else:
            result = pattern.sub("[REDACTED]", result)

    if len(result) > MAX_OUTPUT_CHARS:
        result = result[:MAX_OUTPUT_CHARS] + "\n\n[输出过长，已截断]"
    return result
