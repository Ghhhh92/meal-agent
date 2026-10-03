"""会话响应头的可逆 UTF-8 编码；utf8: 是头部传输格式的保留前缀。"""

from urllib.parse import quote, unquote

PREFIX = "utf8:"


def encode_session_header(value: str) -> str:
    """普通可打印 ASCII 原样返回，其余编码；业务层仍使用原始 ID。"""
    if not value.startswith(PREFIX) and all(" " <= char <= "~" for char in value):
        return value
    return PREFIX + quote(value, safe="")


def decode_session_header(value: str) -> str:
    """只解码规范的传输格式，普通请求头和格式不合法的值保持原样。"""
    if value.startswith(PREFIX):
        try:
            decoded = unquote(value[len(PREFIX) :], encoding="utf-8", errors="strict")
        except UnicodeDecodeError:
            return value
        if encode_session_header(decoded) == value:
            return decoded
    return value
