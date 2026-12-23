from functools import lru_cache
import regex


class PatternTimeout(ValueError):
    pass


def keywords(values):
    if (not isinstance(values, list) or len(values) > 16 or
            any(not isinstance(word, str) or not 1 <= len(word.strip()) <= 64 for word in values)):
        raise ValueError("关键词最多 16 个，每个 1 至 64 字")
    return list(dict.fromkeys(word.strip() for word in values))


@lru_cache(maxsize=128)
def compile_pattern(pattern):
    try:
        return regex.compile(pattern, regex.IGNORECASE) if pattern else None
    except (regex.error, RecursionError, OverflowError):
        raise ValueError("正则表达式无效") from None


def pattern_value(pattern):
    if not isinstance(pattern, str) or len(pattern) > 160:
        raise ValueError("正则表达式最多 160 字")
    compile_pattern(pattern)
    return pattern


def matcher(include, exclude, pattern, *, timeout=0.02):
    includes, excludes = [word.casefold() for word in include], [word.casefold() for word in exclude]
    compiled = compile_pattern(pattern)

    def accepts(text):
        folded = text.casefold()
        if (includes and not any(word in folded for word in includes)) or any(word in folded for word in excludes):
            return False
        if compiled is None:
            return True
        try:
            return compiled.search(text, timeout=timeout) is not None
        except TimeoutError:
            raise PatternTimeout("正则匹配超时，请简化表达式") from None

    return accepts
