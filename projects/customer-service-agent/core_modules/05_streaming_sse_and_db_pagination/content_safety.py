"""双向文本内容安全护栏（输入与输出敏感词脱敏）。

特性：
  - NFKC 全角折叠，防止全角字母/符号绕过；
  - 字符间插入任意空白或零宽字符对抗（_SEPARATOR_RE）；
  - 支持 "*" 通配符（匹配 0~2 个任意字符）；
  - 三级 lru_cache 缓存编译后的正则，命中片段替换为等长 "*"。
"""

import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Optional

from app.config.settings import settings

DEFAULT_BANNED_WORDS = (
    "傻*",
    "操*",
    "妈的",
    "fuck",
    "shit",
    "赌博",
    "色情",
    "暴力",
    "政治敏感",
    "广告",
    "加微信",
    "代购",
)

_SEPARATOR_RE = r"[\s\u200b\u200c\u200d\ufeff]*"


def _load_words_from_file() -> tuple[str, ...]:
    """从配置路径读取敏感词规则（每行一条，# 开头为注释）。"""
    file_name = getattr(settings, "SENSITIVE_WORDS_FILE", None)
    if not file_name:
        return ()

    path = Path(file_name)
    if not path.exists():
        return ()

    words = []
    for line in path.read_text(encoding="utf-8").splitlines():
        word = line.strip()
        if word and not word.startswith("#"):
            words.append(word)
    return tuple(words)


@lru_cache(maxsize=1)
def get_sensitive_words() -> tuple[str, ...]:
    """返回当前生效的去重敏感词规则元组。"""
    configured = tuple(getattr(settings, "SENSITIVE_WORDS", ()) or ())
    words = configured + _load_words_from_file()
    if not words:
        words = DEFAULT_BANNED_WORDS
    return tuple(dict.fromkeys(words))


@lru_cache(maxsize=256)
def _compile_rule(rule: str) -> Optional[re.Pattern[str]]:
    """将单条敏感词规则编译为抗零宽/空白插入的正则表达式。"""
    if not rule:
        return None

    parts = []
    for char in rule:
        if char == "*":
            parts.append(".{0,2}")
        else:
            parts.append(re.escape(char))

    return re.compile(_SEPARATOR_RE.join(parts), flags=re.IGNORECASE)


@lru_cache(maxsize=1)
def _get_patterns() -> tuple[re.Pattern[str], ...]:
    """返回已编译并缓存的敏感词正则集合。"""
    return tuple(
        pattern
        for pattern in (_compile_rule(rule) for rule in get_sensitive_words())
        if pattern is not None
    )


def clear_sensitive_word_cache() -> None:
    """清空三级敏感词缓存（供测试或词表刷新后调用）。"""
    get_sensitive_words.cache_clear()
    _compile_rule.cache_clear()
    _get_patterns.cache_clear()


def filter_sensitive_words(text: str) -> str:
    """对输入/输出文本做 NFKC 归一化并按等长 "*" 替换敏感片段。"""
    if not text:
        return text

    normalized = unicodedata.normalize("NFKC", text)
    for pattern in _get_patterns():
        normalized = pattern.sub(lambda match: "*" * len(match.group(0)), normalized)
    return normalized
