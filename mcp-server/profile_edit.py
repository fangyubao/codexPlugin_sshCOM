"""Edit the fields exposed by the panel without replacing unrelated profile data."""
from __future__ import annotations

import re
import uuid
from urllib.parse import unquote, urlsplit


FIELDS = {
    "ssh": {"host", "port", "username", "admin_username", "workspace", "metadata"},
    "serial": {"serial_port", "baud_rate", "data_bits", "parity"},
    "adb": {"adb_serial"},
}
LIMITS = {"port": (1, 65535), "baud_rate": (1, 2**31 - 1), "data_bits": (5, 8)}
XPRA_FLAGS = ("ssh", "reconnect", "follow")


def validate_xpra_settings(value):
    """Normalize an SSH profile's Xpra preferences without persisting login data."""
    if not isinstance(value, dict) or value.keys() - {"url", *XPRA_FLAGS}:
        raise ValueError("桌面联动设置无效")
    flags = {name: value.get(name, True) for name in XPRA_FLAGS}
    if any(type(flag) is not bool for flag in flags.values()):
        raise ValueError("桌面联动开关无效")
    url = value.get("url", "")
    error = "请填写有效的 HTTPS 桌面地址，不得包含凭据、查询参数或片段。仅本机回环地址支持 HTTP。"
    if not isinstance(url, str) or len(url) > 2048 or re.search(r"[\x00-\x1f\x7f\\?#@]", url):
        raise ValueError(error)
    url = url.strip()
    if url:
        try:
            parsed = urlsplit(url)
            host, port = parsed.hostname, parsed.port
        except ValueError:
            raise ValueError(error) from None
        local = host in ("127.0.0.1", "localhost", "::1")
        if (not host or port == 0 or re.search(r"[%<>^|]", parsed.netloc) or re.search(r"\s", url)
                or ("[" in parsed.netloc and not re.fullmatch(r"\[[0-9A-Fa-f:.]+\](?::[0-9]+)?", parsed.netloc))
                or parsed.netloc.endswith(":") or (parsed.scheme != "https" and not (parsed.scheme == "http" and local))
                or re.search(r"(?i)(?:password|passwd|token|secret|authorization)\s*=", unquote(parsed.path))):
            raise ValueError(error)
        url = parsed._replace(path=parsed.path or "/").geturl()
    return {"url": url, **flags}


def _changes(current, patch, active):
    if patch.keys() - FIELDS[current.kind] - {"id", "name"}:
        raise ValueError("不能更改设备类型或凭据引用")
    changes = {}
    for key, value in patch.items():
        if key == "id":
            continue
        if key == "metadata":
            if not isinstance(value, dict) or value.keys() != {"xpra"}:
                raise ValueError("仅支持编辑桌面联动设置")
            value = {**(current.metadata or {}), "xpra": validate_xpra_settings(value["xpra"])}
        elif key in LIMITS:
            low, high = LIMITS[key]
            if type(value) is not int or not low <= value <= high:
                raise ValueError("端口号、波特率或数据位超出有效范围")
        else:
            if not isinstance(value, str) or any(c in value for c in "\r\n\0"):
                raise ValueError("设备字段无效")
            value = value.strip()
            if key in {"name", "host", "serial_port", "adb_serial"} and not value:
                raise ValueError("请填写设备名称和连接地址")
            if key == "parity" and value not in {"N", "E", "O", "M", "S"}:
                raise ValueError("串口校验方式无效")
            if key == "workspace":
                value = value or "~"
            if key == "admin_username":
                value = value or None
        if value == getattr(current, key):
            continue
        if active and key not in {"name", "workspace", "metadata"}:
            raise ValueError("请先断开这台设备，再修改连接地址、账号或端口参数")
        changes[key] = value
    # An older editor may change the SSH endpoint without showing the custom
    # desktop URL. Keep that binding only when it was explicitly resubmitted.
    if "metadata" not in patch and changes.keys() & {"host", "port", "username"}:
        previous = (current.metadata or {}).get("xpra")
        if isinstance(previous, dict) and previous.get("url"):
            changes["metadata"] = {**current.metadata, "xpra": {**previous, "url": ""}}
    return changes


def edit_profile(store, credentials, current, active, args):
    """The caller serializes this operation with connects and profile writes."""
    changes = _changes(current, args["device"], active)
    if "name" in changes and any(row.id != current.id and row.name == changes["name"] for row in store.all()):
        raise ValueError("已有同名设备，请换一个名称")
    if any(not isinstance(args.get(key, ""), str) for key in ("password", "admin_password")):
        raise ValueError("密码格式无效")
    replacements = {k: args[k] for k in ("password", "admin_password") if args.get(k)}
    if replacements and current.kind != "ssh":
        raise ValueError("仅 SSH 设备支持密码")
    if not changes and not replacements:
        return current

    # New refs isolate shared credentials and keep the old pair usable if
    # either keyring write or the final atomic profile replacement fails.
    staged, retired = [], set()
    try:
        for key, secret in replacements.items():
            field = key + "_ref"
            default = current.id + ":" + key.replace("_", "-")
            retired.add(getattr(current, field) or default)
            ref = default + ":" + uuid.uuid4().hex
            staged.append(ref)
            credentials.store_replacement(ref, secret)
            changes[field] = ref
            if key == "password":
                changes["auth_method"] = "password"
            else:
                changes["privilege_mode"] = "sudo"
        updated = store.upsert({**current.to_dict(), **changes})
    except Exception:
        for ref in staged:
            credentials.delete(ref)
        raise
    if retired:
        keep = store.referenced_credential_refs(exclude_device_id=current.id)
        keep.update([updated.password_ref, updated.admin_password_ref, updated.passphrase_ref])
        for ref in retired - keep:
            credentials.delete(ref)
    return updated
