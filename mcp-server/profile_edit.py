"""Edit the fields exposed by the panel without replacing unrelated profile data."""
from __future__ import annotations

import uuid


FIELDS = {
    "ssh": {"host", "port", "username", "admin_username", "workspace"},
    "serial": {"serial_port", "baud_rate", "data_bits", "parity"},
    "adb": {"adb_serial"},
}
LIMITS = {"port": (1, 65535), "baud_rate": (1, 2**31 - 1), "data_bits": (5, 8)}


def _changes(current, patch, active):
    if patch.keys() - FIELDS[current.kind] - {"id", "name"}:
        raise ValueError("不能更改设备类型或凭据引用")
    changes = {}
    for key, value in patch.items():
        if key == "id":
            continue
        if key in LIMITS:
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
        if active and key not in {"name", "workspace"}:
            raise ValueError("请先断开这台设备，再修改连接地址、账号或端口参数")
        changes[key] = value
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
