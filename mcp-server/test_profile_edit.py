"""Panel profile edits use a temporary device store and a private fake keyring."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import server
from profile_edit import validate_xpra_settings


class ProfileEditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, RDA_CONFIG_DIR=temp.name)
        env.start()
        self.addCleanup(env.stop)
        self.secrets = {"board:password": "old-login", "shared": "old-admin"}
        self.vault = Mock()
        self.vault.set_password.side_effect = lambda service, ref, pw: self.secrets.update({ref: pw})
        self.vault.get_password.side_effect = lambda service, ref: self.secrets.get(ref)
        self.vault.delete_password.side_effect = lambda service, ref: self.secrets.pop(ref, None)
        vault = patch.object(server, "keyring", self.vault)
        vault.start()
        self.addCleanup(vault.stop)
        self.app = server.App()
        self.addCleanup(self.app.close)
        self.call = self.app.dispatch_tool
        self.original = self.app.devices.upsert({
            "id": "board", "name": "开发板", "host": "board.invalid", "username": "test",
            "password_ref": "board:password", "admin_password_ref": "shared", "privilege_mode": "sudo",
            "private_key_path": "/private/test-key", "passphrase_ref": "key-ref",
            "metadata": {"project": "project"}, "sudo_timeout_sec": 120,
        })
        self.app.devices.upsert({"id": "b", "name": "Other", "password_ref": "shared"})

    def edit(self, **kwargs):
        return self.call("remote_update_device", {"device": {"id": "board"}, **kwargs})["device"]

    def live(self):
        session = server.SSHSession("live", self.original, self.app.credentials)
        session.client = Mock()
        session.connected = True
        session.cwd = "/work"
        self.app.sessions.sessions[session.id] = session
        return session

    def test_missing_and_rejected_saved_login_are_distinct(self):
        ssh = Mock()
        ssh.AuthenticationException = type("AuthenticationException", (Exception,), {})
        device = server.Device(id="test", name="Test", host="example.invalid",
                               auth_method="password", password_ref="board:password")
        with patch.object(server, "paramiko", ssh):
            client = ssh.SSHClient.return_value
            client.connect.side_effect = ssh.AuthenticationException("Authentication failed")
            with self.assertRaisesRegex(server.RDAError, "账号或密码"):
                server.SSHSession("s", device, self.app.credentials).connect()
            self.assertEqual(client.connect.call_args.kwargs["password"], "old-login")
            self.secrets.clear()
            client.connect.side_effect = Exception("No authentication methods available")
            with self.assertRaisesRegex(server.RDAError, "凭据库未能读取"):
                server.SSHSession("s", device, self.app.credentials).connect()

    def test_live_rename_preserves_selection_and_profile(self):
        live = self.live()
        self.call("remote_set_target_selection", {"active_device_id": "board", "device_ids": ["b", "board"]})
        saved = self.edit(device={"id": "board", "name": "主板 🚀", "workspace": "~/new"}, password="")
        untouched = self.original.to_dict()
        for key in ("name", "workspace", "updated_at"):
            untouched[key] = saved[key]
        self.assertEqual(saved, untouched)
        self.assertEqual(saved["name"], "主板 🚀")
        self.assertEqual(server.DeviceStore().get("board").to_dict(), saved)
        state = self.call("remote_list_devices", {})
        self.assertEqual(len(state["devices"]), 2)
        self.assertEqual(state["selected_device_ids"], ["b", "board"])
        self.assertEqual(state["active_target"]["name"], saved["name"])
        self.assertEqual(state["active_target"]["session_id"], live.id)
        self.assertEqual(live.device.name, saved["name"])
        self.assertEqual(live.cwd, "/work")
        self.assertFalse(self.vault.mock_calls)

    def test_desktop_preferences_keep_metadata_credentials_and_live_selection(self):
        live = self.live()
        self.call("remote_set_target_selection", {"active_device_id": "board", "device_ids": ["b"]})
        settings = {"url": "https://desktop.invalid:14500/app/", "ssh": False, "reconnect": False, "follow": True}
        saved = self.edit(device={"id": "board", "metadata": {"xpra": settings}})
        self.assertEqual(saved["metadata"], {"project": "project", "xpra": settings})
        self.assertEqual(server.DeviceStore().get("board").metadata, saved["metadata"])
        self.assertEqual(live.device.metadata, saved["metadata"])
        self.assertEqual(live.device.password_ref, "board:password")
        self.assertEqual(live.device.admin_password_ref, "shared")
        self.assertEqual(self.call("remote_list_devices", {})["selected_device_ids"], ["b"])
        self.assertTrue(live.connected)
        self.assertFalse(self.vault.mock_calls)

    def test_desktop_defaults_and_address_validation(self):
        default = {"url": "", "ssh": True, "reconnect": True, "follow": True}
        self.assertEqual(validate_xpra_settings({}), default)
        for url in ("https://board.invalid:14500", "https://[2001:db8::3]", "http://localhost:1234",
                    "http://[::1]:54321", "http://127.0.0.1:14500"):
            self.assertEqual(validate_xpra_settings({"url": url}), {**default, "url": url + "/"})
        values = [None, [], {"ssh": "false"}, {"follow": 1}, {"reconnect": 0}, {"other": True}]
        for url in ([], "ftp://host/", "http://board.invalid/", "http://localhost.evil/", "https://",
                    "https://name:example-secret@host/", "https://host/?password=example-secret",
                    "https://host/#example-secret", "https://host/token%3Dexample-secret", "https://[bad",
                    "http://[::1]other/", "https://host:0", "https://host:65536", "https://host\\other/", "https://host/\n"):
            values.append({"url": url})
        for value in values:
            with self.subTest(value=value), self.assertRaises(server.RDAError) as caught:
                self.edit(device={"id": "board", "metadata": {"xpra": value}}, password="unused")
            self.assertNotIn("example-secret", str(caught.exception))
        self.assertFalse(self.vault.mock_calls)
        self.assertEqual(server.DeviceStore().get("board"), self.original)

    def test_desktop_only_patches_and_explicit_binding_after_endpoint_change(self):
        url = "https://gateway.invalid/desktop/"
        patch = {"xpra": {"url": url, "follow": False}}
        self.edit(device={"id": "board", "metadata": patch})
        self.app.devices.upsert({"id": "serial", "kind": "serial"})
        for target, metadata in (("serial", patch), ("board", {"project": "overwrite"}), ("board", {})):
            with self.assertRaises(server.RDAError):
                self.edit(device={"id": target, "metadata": metadata})
        saved = self.edit(device={"id": "board", "host": "new.invalid", "metadata": patch})
        self.assertEqual(saved["metadata"]["xpra"]["url"], url)
        # Legacy clients changing SSH targets cannot keep an unseen desktop mapping.
        changed = self.edit(device={"id": "board", "port": 2201})
        self.assertEqual(changed["metadata"]["xpra"]["url"], "")
        self.assertFalse(changed["metadata"]["xpra"]["follow"])
        self.assertEqual(changed["metadata"]["project"], "project")

    def test_remembering_just_verified_admin_preserves_only_matching_lease(self):
        live = self.live()
        live.admin_active = True
        live.session_admin_password = "verified"
        self.edit(admin_password="verified")
        self.assertTrue(live.admin_active)
        self.assertEqual(live.session_admin_password, "verified")
        self.edit(admin_password="different")
        self.assertFalse(live.admin_active)
        self.assertIsNone(live.session_admin_password)

    def test_credential_rotation_and_next_login(self):
        live = self.live()
        live.session_password = live.session_admin_password = "stale"
        saved = self.edit(password="replacement-login", admin_password="replacement-admin")
        self.assertNotIn("board:password", self.secrets)
        self.assertEqual(self.secrets["shared"], "old-admin")
        self.assertEqual(self.app.credentials.get(saved["password_ref"]), "replacement-login")
        self.assertEqual(self.app.credentials.get(saved["admin_password_ref"]), "replacement-admin")
        self.assertIsNone(live.session_password)
        self.assertIsNone(live.session_admin_password)
        self.assertTrue(live.connected)
        with patch.object(live, "_exec_with_input", return_value={"exit_code": 0}) as elevate:
            live.elevate(self.app.credentials)
            self.assertEqual(elevate.call_args.args[1], "replacement-admin")
        live.admin_active = False
        self.app.sessions.disconnect(live.id)
        # Recreate the app and perform an SSH login with an isolated transport.
        reopened = server.App()
        self.addCleanup(reopened.close)
        with patch.object(server, "paramiko") as ssh, \
             patch.object(server.SSHSession, "_detect_terminal_encoding", return_value="utf-8"), \
             patch.object(server.SSHSession, "_pwd", return_value="/work"):
            reopened.sessions.connect("board")
            self.assertEqual(ssh.SSHClient.return_value.connect.call_args.kwargs["password"], "replacement-login")
        for content in [json.dumps(saved), *(f.read_text("utf-8") for f in self.root.iterdir() if f.is_file())]:
            self.assertNotIn("replacement-login", content)
            self.assertNotIn("replacement-admin", content)

    def test_store_failure_does_not_publish_profile_or_lose_previous_passwords(self):
        initial = dict(self.secrets)
        live = self.live()
        with patch.object(self.app.devices, "_save", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.edit(device={"id": "board", "name": "wrong"}, password="new", admin_password="new2")
        self.assertEqual(self.secrets, initial)
        self.assertIs(self.app.devices.get("board"), self.original)
        self.assertIs(live.device, self.original)
        self.assertEqual(server.DeviceStore().get("board"), self.original)

    def test_second_keyring_write_failure_is_redacted_and_rolled_back(self):
        initial = dict(self.secrets)
        write = self.vault.set_password.side_effect

        def fail_second(service, ref, secret):
            if "admin-password" in ref:
                raise ValueError(secret)
            write(service, ref, secret)

        self.vault.set_password.side_effect = fail_second
        result = self.app.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": "remote_update_device", "arguments": {
                                      "device": {"id": "board"}, "password": "pw-A", "admin_password": "pw-B"}}})
        self.assertTrue(result["result"]["isError"])
        self.assertEqual(self.secrets, initial)
        self.assertEqual(self.app.devices.get("board"), self.original)
        data = json.dumps(result) + self.app.audit.path.read_text("utf-8")
        self.assertNotIn("pw-A", data)
        self.assertNotIn("pw-B", data)

    def test_missing_keyring_still_allows_rename(self):
        with patch.object(server, "keyring", None):
            with self.assertRaises(server.RDAError):
                self.edit(password="cannot-persist")
            saved = self.edit(device={"id": "board", "name": "still works"})
            self.assertEqual(saved["password_ref"], "board:password")

    def test_stale_panel_cannot_restore_previous_profile_or_credentials(self):
        other = server.App()
        self.addCleanup(other.close)
        saved = self.edit(device={"id": "board", "name": "Renamed"}, password="rotated")
        secrets = dict(self.secrets)
        stale = {"device": {"id": "board", "name": "Outdated"}, "password": "stale",
                 "expected_updated_at": self.original.updated_at}
        with self.assertRaises(server.RDAError):
            other.dispatch_tool("remote_update_device", stale)
        self.assertEqual(self.secrets, secrets)
        rows = other.dispatch_tool("remote_list_devices", {})["devices"]
        self.assertEqual(rows[0]["name"], "Renamed")
        with self.assertRaises(server.RDAError):
            other.dispatch_tool("remote_update_device", stale)
        self.assertEqual(self.secrets, secrets)
        self.assertEqual(server.DeviceStore().get("board").to_dict(), saved)
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_reject_deleted_duplicate_invalid_or_connected_destinations(self):
        self.live()
        for patch_data in ({"id": "gone"}, {"name": "Other"}, {"name": " "}, {"kind": "adb"},
                           {"admin_username": "other"}, {"host": "other.invalid"}, {"username": "other"},
                           {"port": 2022}, {"password_ref": "custom"}, {"password": "bad"}, {"port": 0}):
            with self.subTest(patch_data=patch_data), self.assertRaises(server.RDAError):
                self.edit(device={"id": "board", **patch_data}, password="unused")
        self.assertFalse(self.vault.mock_calls)
        self.assertEqual(len(self.app.devices.all()), 2)

    def test_disconnected_ssh_serial_and_usb(self):
        saved = self.edit(device={"id": "board", "host": "next.invalid", "port": 1022, "username": "next"})
        self.assertEqual((saved["host"], saved["port"], saved["username"]), ("next.invalid", 1022, "next"))
        self.app.devices.upsert({"id": "serial", "kind": "serial", "stop_bits": 2, "flow_control": "rtscts"})
        self.app.devices.upsert({"id": "usb", "kind": "adb", "adb_serial": "old"})
        serial = self.edit(device={"id": "serial", "serial_port": "COM2", "baud_rate": 1500000})
        self.assertEqual((serial["serial_port"], serial["baud_rate"]), ("COM2", 1500000))
        self.assertEqual((serial["stop_bits"], serial["flow_control"]), (2, "rtscts"))
        self.assertEqual(self.edit(device={"id": "usb", "adb_serial": "A-2"})["adb_serial"], "A-2")
        with self.assertRaises(server.RDAError):
            self.edit(device={"id": "usb"}, admin_password="unused")
        self.assertFalse(self.vault.mock_calls)


if __name__ == "__main__":
    unittest.main()
