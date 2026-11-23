"""从 APK / IPA 安装包中解析版本信息。

只读取压缩包内的清单文件，不会把整个安装包载入内存。
Android 的 `AndroidManifest.xml` 是二进制 XML（AXML），这里实现一个最小解析器，
只提取 `<manifest>` 上的 package / versionName / versionCode。
"""

from __future__ import annotations

import plistlib
import re
import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path

from fastapi import UploadFile

_MAX_MANIFEST_BYTES = 8 * 1024 * 1024

# AXML chunk types
_XML_TYPE = 0x0003
_STRING_POOL_TYPE = 0x0001
_START_ELEMENT_TYPE = 0x0102

# Res_value data types
_TYPE_STRING = 0x03


class PackageMetadataError(Exception):
    """安装包格式不受支持或缺少版本信息。"""


@dataclass(slots=True)
class PackageMetadata:
    platform: str
    version_name: str | None
    build_number: int | None
    package_name: str | None


def _decode_length8(data: bytes, pos: int) -> tuple[int, int]:
    value = data[pos]
    pos += 1
    if value & 0x80:
        value = ((value & 0x7F) << 8) | data[pos]
        pos += 1
    return value, pos


def _decode_string_pool(chunk: bytes) -> list[str]:
    header_size = struct.unpack_from("<H", chunk, 2)[0]
    string_count = struct.unpack_from("<I", chunk, 8)[0]
    flags = struct.unpack_from("<I", chunk, 16)[0]
    strings_start = struct.unpack_from("<I", chunk, 20)[0]
    if string_count == 0:
        return []
    offsets_end = header_size + 4 * string_count
    if offsets_end > len(chunk):
        raise PackageMetadataError("AndroidManifest.xml 字符串池损坏")
    offsets = struct.unpack_from(f"<{string_count}I", chunk, header_size)
    utf8 = bool(flags & 0x100)
    strings: list[str] = []
    for offset in offsets:
        pos = strings_start + offset
        if pos >= len(chunk):
            strings.append("")
            continue
        if utf8:
            _, pos = _decode_length8(chunk, pos)  # UTF-16 长度，忽略
            length, pos = _decode_length8(chunk, pos)
            strings.append(chunk[pos : pos + length].decode("utf-8", "replace"))
        else:
            length = struct.unpack_from("<H", chunk, pos)[0]
            pos += 2
            if length & 0x8000:
                low = struct.unpack_from("<H", chunk, pos)[0]
                length = ((length & 0x7FFF) << 16) | low
                pos += 2
            strings.append(chunk[pos : pos + length * 2].decode("utf-16-le", "replace"))
    return strings


def _attribute_value(
    data: bytes, pos: int, strings: list[str]
) -> str:
    raw_value = struct.unpack_from("<I", data, pos + 8)[0]
    data_type = data[pos + 15]
    typed = struct.unpack_from("<I", data, pos + 16)[0]
    if data_type == _TYPE_STRING and typed < len(strings):
        return strings[typed]
    if raw_value != 0xFFFFFFFF and raw_value < len(strings):
        return strings[raw_value]
    return str(typed)


def _manifest_attributes(data: bytes) -> dict[str, str]:
    if len(data) < 8:
        raise PackageMetadataError("AndroidManifest.xml 内容为空")
    xml_type, xml_header, xml_size = struct.unpack_from("<HHI", data, 0)
    if xml_type != _XML_TYPE:
        raise PackageMetadataError("AndroidManifest.xml 不是二进制 XML")
    end = min(len(data), xml_size)
    strings: list[str] | None = None
    pos = xml_header
    while pos + 8 <= end:
        chunk_type, chunk_header, chunk_size = struct.unpack_from("<HHI", data, pos)
        if chunk_size < 8 or pos + chunk_size > end:
            break
        chunk = data[pos : pos + chunk_size]
        if chunk_type == _STRING_POOL_TYPE:
            strings = _decode_string_pool(chunk)
        elif chunk_type == _START_ELEMENT_TYPE and strings is not None:
            name_index = struct.unpack_from("<I", chunk, 20)[0]
            if name_index < len(strings) and strings[name_index] == "manifest":
                attr_start, attr_size, attr_count = struct.unpack_from("<HHH", chunk, 24)
                attrs: dict[str, str] = {}
                base = 16 + attr_start
                for index in range(attr_count):
                    offset = base + index * attr_size
                    if offset + 20 > len(chunk):
                        break
                    attr_name_index = struct.unpack_from("<I", chunk, offset + 4)[0]
                    if attr_name_index >= len(strings):
                        continue
                    attrs[strings[attr_name_index]] = _attribute_value(chunk, offset, strings)
                return attrs
        pos += chunk_size
    raise PackageMetadataError("AndroidManifest.xml 中没有找到 manifest 节点")


def _positive_int(value: str | None) -> int | None:
    if not value:
        return None
    match = re.search(r"\d+", value)
    if match is None:
        return None
    number = int(match.group(0))
    return number if number > 0 else None


def _parse_apk(archive: zipfile.ZipFile) -> PackageMetadata:
    try:
        info = archive.getinfo("AndroidManifest.xml")
    except KeyError as exc:
        raise PackageMetadataError("APK 中缺少 AndroidManifest.xml") from exc
    if info.file_size > _MAX_MANIFEST_BYTES:
        raise PackageMetadataError("AndroidManifest.xml 体积异常")
    attrs = _manifest_attributes(archive.read(info))
    return PackageMetadata(
        platform="android",
        version_name=attrs.get("versionName") or None,
        build_number=_positive_int(attrs.get("versionCode")),
        package_name=attrs.get("package") or None,
    )


def _parse_ipa(archive: zipfile.ZipFile) -> PackageMetadata:
    info = None
    for name in archive.namelist():
        if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", name):
            info = archive.getinfo(name)
            break
    if info is None:
        raise PackageMetadataError("IPA 中缺少 Payload/*.app/Info.plist")
    if info.file_size > _MAX_MANIFEST_BYTES:
        raise PackageMetadataError("Info.plist 体积异常")
    try:
        plist = plistlib.loads(archive.read(info))
    except Exception as exc:
        raise PackageMetadataError("Info.plist 解析失败") from exc
    version_name = str(plist.get("CFBundleShortVersionString") or "").strip() or None
    build_number = _positive_int(str(plist.get("CFBundleVersion") or ""))
    package_name = str(plist.get("CFBundleIdentifier") or "").strip() or None
    return PackageMetadata(
        platform="ios",
        version_name=version_name,
        build_number=build_number,
        package_name=package_name,
    )


def parse_stream(fileobj, filename: str, platform: str) -> PackageMetadata:
    """从可 seek 的二进制流解析安装包版本信息（对象存储登记阶段复用）。"""
    suffix = Path(filename).suffix.lower()
    expected = ".apk" if platform == "android" else ".ipa"
    if suffix != expected:
        raise PackageMetadataError(
            "Android 版本请上传 .apk 文件" if platform == "android" else "iOS 版本请上传 .ipa 文件"
        )
    fileobj.seek(0)
    try:
        with zipfile.ZipFile(fileobj) as archive:
            if platform == "android":
                return _parse_apk(archive)
            return _parse_ipa(archive)
    except zipfile.BadZipFile as exc:
        raise PackageMetadataError("安装包不是有效的 APK / IPA 文件") from exc
    finally:
        fileobj.seek(0)


async def parse_package(upload: UploadFile, platform: str) -> PackageMetadata:
    """读取安装包清单，返回解析到的版本信息。"""
    await upload.seek(0)
    try:
        return parse_stream(upload.file, upload.filename or "", platform)
    finally:
        await upload.seek(0)
