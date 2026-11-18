"""上传模板的准入校验。

解析在 API 进程里同步执行，因此必须在打开文档之前拦住畸形包：
超大压缩包、条目爆炸、压缩比异常（zip 炸弹）都会把进程拖死，
而线程超时无法真正终止一个正在解压的线程。
"""

from __future__ import annotations

import io
import zipfile

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_ENTRIES = 2000
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100
BATCH_MAX_FILES = 100


class ReportUploadError(ValueError):
    """上传内容不满足模板准入条件。"""


def inspect_docx(data: bytes, *, filename: str = "") -> dict[str, int]:
    """校验 docx 包结构与规模，返回条目数和解压后字节数。

    读取的是 zip 中央目录声明的尺寸；实际解压时 zipfile 会校验条目长度，
    声明与实际不符会直接报错，因此这里不需要预先解压全部内容。
    """
    if not data:
        raise ReportUploadError("上传文件为空")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ReportUploadError(
            f"文件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB 上限，请精简模板后重新上传"
        )
    if filename and not filename.lower().endswith(".docx"):
        raise ReportUploadError("仅支持 .docx 模板；旧版 .doc 请先用 Word 另存为 .docx")

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            infos = package.infolist()
            names = {info.filename for info in infos}
            if "word/document.xml" not in names:
                raise ReportUploadError("文件不是有效的 Word 文档（缺少 word/document.xml）")
            if len(infos) > MAX_ENTRIES:
                raise ReportUploadError(f"文档内部条目过多（{len(infos)} 个），疑似异常文件")
            uncompressed = sum(max(info.file_size, 0) for info in infos)
            if uncompressed > MAX_UNCOMPRESSED_BYTES:
                raise ReportUploadError(
                    f"文档解压后超过 {MAX_UNCOMPRESSED_BYTES // (1024 * 1024)}MB，疑似异常文件"
                )
            ratio = uncompressed / max(len(data), 1)
            if ratio > MAX_COMPRESSION_RATIO:
                raise ReportUploadError(f"文档压缩比异常（{ratio:.0f}:1），疑似异常文件")
    except zipfile.BadZipFile as exc:
        raise ReportUploadError("文件不是有效的 .docx 压缩包") from exc

    return {"entries": len(infos), "uncompressed_bytes": uncompressed}


def split_batch_archive(data: bytes, *, filename: str = "") -> list[tuple[str, bytes]]:
    """把上传的压缩包拆成 (文件名, 内容) 列表，只保留 .docx 条目。

    批量上传只接受 zip；单个 docx 直接走同步入口，不经过这里。
    """
    if len(data) > MAX_UPLOAD_BYTES * 5:
        raise ReportUploadError("批量压缩包过大，请拆成多个包上传")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            infos = package.infolist()
            if len(infos) > MAX_ENTRIES:
                raise ReportUploadError(f"压缩包条目过多（{len(infos)} 个），请拆分后上传")
            items: list[tuple[str, bytes]] = []
            total = 0
            for info in infos:
                if info.is_dir() or not info.filename.lower().endswith(".docx"):
                    continue
                if "__MACOSX" in info.filename or info.filename.startswith("."):
                    continue
                # 分块读：单个条目声明得再大也不会一次占满内存，超限立即中止。
                buffer = bytearray()
                with package.open(info) as handle:
                    while True:
                        chunk = handle.read(1 << 20)
                        if not chunk:
                            break
                        buffer.extend(chunk)
                        total += len(chunk)
                        if total > MAX_UNCOMPRESSED_BYTES:
                            raise ReportUploadError("压缩包解压后体积过大，请拆分后上传")
                items.append((info.filename.rsplit("/", 1)[-1], bytes(buffer)))
    except zipfile.BadZipFile as exc:
        raise ReportUploadError("批量上传需要 zip 格式的压缩包") from exc

    if not items:
        raise ReportUploadError("压缩包里没有 .docx 文件")
    if len(items) > BATCH_MAX_FILES:
        raise ReportUploadError(f"单次最多上传 {BATCH_MAX_FILES} 份模板，请拆分后上传")
    return items
