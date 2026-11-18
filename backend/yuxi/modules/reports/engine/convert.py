"""引擎输入守卫：本平台只接受 .docx，不做旧版 .doc 转换。

上游 docx_filler 依赖 Word / LibreOffice 把 Word 97-2003 的二进制 .doc
转成 .docx。平台运行在容器里，没有这个外部转换器，因此这里把转换入口
收敛成"校验即通过"：真 .docx 原样返回，其它格式在解析前显式失败，
不留下需要人工排查的半成品。
"""

from __future__ import annotations

import os
import zipfile

SUPPORTED_DOCX = ".docx"
DEFAULT_CACHE_DIR = ""


class ConvertError(RuntimeError):
    """输入不是可解析的 .docx。"""


def is_zip_package(path: str) -> bool:
    """判断是否为带 word/document.xml 的 OOXML 包。"""
    try:
        with zipfile.ZipFile(path) as package:
            return "word/document.xml" in package.namelist()
    except Exception:
        return False


def needs_conversion(path: str) -> bool:
    """既不是合法 docx 又存在文件时，上游会送去做格式转换。"""
    if not os.path.exists(path):
        return False
    return not is_zip_package(path)


def ensure_docx(path: str, cache_dir: str | None = None, force: bool = False) -> str:
    """校验并原样返回 .docx 路径；旧版 .doc 等格式直接拒绝。"""
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    if is_zip_package(path):
        return path
    raise ConvertError("仅支持 .docx 模板；请先用 Word 另存为 .docx 再上传")
