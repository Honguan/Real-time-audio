import ctypes
import sys


_LCMAP_TRADITIONAL_CHINESE = 0x04000000
# Phrases the Windows character mapping leaves partly Simplified.
_PHRASES = {
    "什么": "什麼", "怎么": "怎麼", "這么": "這麼", "那么": "那麼", "多么": "多麼",
    "以后": "以後", "然后": "然後", "之后": "之後", "最后": "最後",
    "這里": "這裡", "那里": "那裡", "哪里": "哪裡", "干凈": "乾淨",
}


def to_traditional(text: str) -> str:
    """Convert Simplified Chinese to Traditional; return the text unchanged when Windows cannot."""
    if not text or sys.platform != "win32":
        return text
    try:
        mapping = ctypes.WinDLL("kernel32").LCMapStringEx
        mapping.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_int, ctypes.c_wchar_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t]
        # Lengths are in UTF-16 code units, not Python characters.
        source = (ctypes.c_wchar_p("zh-TW"), _LCMAP_TRADITIONAL_CHINESE, text, len(text.encode("utf-16-le")) // 2)
        size = mapping(*source, None, 0, None, None, 0)
        if size <= 0:
            return text
        buffer = ctypes.create_unicode_buffer(size)
        written = mapping(*source, buffer, size, None, None, 0)
        if written <= 0:
            return text
        converted = ctypes.wstring_at(buffer, written)
    except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
        return text
    for wrong, right in _PHRASES.items():
        converted = converted.replace(wrong, right)
    return converted
