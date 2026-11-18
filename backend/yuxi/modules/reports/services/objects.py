"""模板原件的对象存储读写。

模板 docx 按内容寻址存放：地址由字节哈希决定，同一份文件无论叫什么都落
到同一个 key，重复上传不会产生第二份字节。删除由服务层按引用计数决定，
本模块只负责单个对象的增删读。
"""

from __future__ import annotations

import asyncio
import base64

from yuxi.infrastructure.minio.client import get_minio_client

BUCKET = "report-templates"
OBJECT_PREFIX = "templates"
MAX_READ_BYTES = 20 * 1024 * 1024

_bucket_ready = False


def object_key_for(template_sha256: str) -> str:
    """按内容哈希生成对象 key；前两位做前缀目录，便于人工浏览。"""
    return f"{OBJECT_PREFIX}/{template_sha256[:2]}/{template_sha256}.docx"


async def _ensure_bucket() -> None:
    """确保私有桶存在；进程内只探测一次。"""
    global _bucket_ready
    if _bucket_ready:
        return
    client = get_minio_client()
    await asyncio.to_thread(client.ensure_bucket_exists, BUCKET)
    _bucket_ready = True


async def put_template(
    data: bytes,
    template_sha256: str,
    *,
    name: str = "",
    hospital: str = "",
) -> str:
    """写入模板原件并返回对象 key；内容已存在时直接复用，不重复上传。"""
    client = get_minio_client()
    key = object_key_for(template_sha256)
    await _ensure_bucket()
    if await client.astat_file(BUCKET, key) is not None:
        return key
    metadata = {"sha256": template_sha256}
    if name:
        # 对象名不可读，把展示名挂到元数据上供运维辨认。
        # S3 元数据只接受 US-ASCII，中文名必须编码后再写。
        metadata["name_b64"] = base64.b64encode(name.encode("utf-8")).decode("ascii")
    if hospital:
        metadata["hospital_b64"] = base64.b64encode(hospital.encode("utf-8")).decode("ascii")
    await client.aupload_file(
        BUCKET,
        key,
        data,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        metadata=metadata,
    )
    return key


async def read_template(object_key: str, *, max_bytes: int = MAX_READ_BYTES) -> bytes:
    """读取模板原件，超过上限直接失败而不是截断。"""
    client = get_minio_client()
    return await client.adownload_file(BUCKET, object_key, max_bytes=max_bytes)


async def delete_template(object_key: str) -> None:
    """删除模板原件；调用方必须先确认没有记录再引用它。"""
    client = get_minio_client()
    await client.adelete_file(BUCKET, object_key)
