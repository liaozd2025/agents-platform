"""用响应正文生成登录用户私有分页的条件 GET 响应。"""

import re
from hashlib import sha256

from fastapi import Response


def conditional_json(body: bytes, if_none_match: list[str] | None) -> Response:
    """弱比较客户端校验值，缓存只属于当前认证身份。"""
    tag = '"' + sha256(body).hexdigest() + '"'
    headers = {
        "ETag": f"W/{tag}",
        "Cache-Control": "private, no-cache",
        "Vary": "Authorization, X-End-User-Id",
    }
    # 条件 GET 使用弱比较。完整匹配引号内的标签，以保留标签中可能出现的逗号。
    validators = ",".join(if_none_match or []).strip()
    if validators == "*" or tag in re.findall(r'(?:^|,)\s*(?:W/)?("[^"]*")\s*(?=,|$)', validators):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)
