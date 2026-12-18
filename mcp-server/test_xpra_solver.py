"""Only mocks are used for session calls, even for the EL8 solver reproduction."""
from __future__ import annotations

import json
import unittest
from unittest.mock import Mock

import xpra_solver as solver


COMMAND = "/usr/bin/dnf -y install xpra xorg-x11-server-Xvfb fluxbox python3-pillow"
HOST = {"manager": "dnf", "distro": "rocky", "release": "8.10", "uid": "0"}
ROCKY_ERROR = """Error:
 Problem: package xpra-4.4.6-1.el8.x86_64 from epel requires js-jquery, but none of the providers can be installed
  - conflicting requests
  - nothing provides web-assets-filesystem needed by js-jquery-3.6.0-1.el8.noarch from epel
"""
OTHER = "Error: nothing provides js-jquery needed by xpra"
TRANSACTION = """Dependencies resolved.
Transaction Summary
Install 15 Packages
Operation aborted.
"""
UNAVAILABLE = "Error: Cache-only enabled but no cache for 'powertools'"
SIGNED = {"exit_code": 0, "stdout": "disabled-signed\n", "stderr": ""}


def error(message):
    return {"exit_code": 1, "stdout": "", "stderr": message}


def host(*responses):
    session = Mock(kind="ssh")
    session.exec.side_effect = responses
    return session


class XpraSolverTests(unittest.TestCase):
    def test_rocky_8_missing_dependency_with_uncached_powertools(self):
        session = host(error(ROCKY_ERROR), SIGNED, error(UNAVAILABLE))
        diag = solver.preflight(session, HOST, COMMAND)
        self.assertEqual(diag["state"], "missing")
        self.assertEqual(diag["missing"], ["web-assets-filesystem"])
        self.assertEqual(diag["temporary_repo"], "powertools")
        for marker in ("js-jquery", "web-assets-filesystem", "PowerTools", "在线验证"):
            self.assertIn(marker, diag["hint"])
        self.assertEqual(session.exec.call_count, 3)
        original, check, scoped = [call.args[0] for call in session.exec.call_args_list]
        for script in (original, scoped):
            self.assertIn(" -C --assumeno ", script)
            self.assertNotIn(" -y ", script)
            self.assertNotIn("makecache", script)
        self.assertNotIn("--enablerepo", original)
        self.assertIn("--enablerepo=powertools", scoped)
        self.assertIn("--setopt=powertools.gpgcheck=1", scoped)
        self.assertIn("RPM-GPG-KEY-rockyofficial", check)
        self.assertIn("not repo.enabled and repo.gpgcheck", check)
        self.assertNotIn("config-manager", str(session.exec.call_args_list))
        session.admin_exec.assert_not_called()

    def test_known_problem_cached_repo_fully_resolves(self):
        diag = solver.preflight(host(error(ROCKY_ERROR), SIGNED, error(TRANSACTION)), HOST, COMMAND)
        self.assertEqual(diag["temporary_repo"], "powertools")
        self.assertIn("缓存预检通过", diag["hint"])

    def test_repo_still_broken_or_not_signed_does_not_offer_fix(self):
        for evidence in (
            [error(ROCKY_ERROR), error("not found")],
            [error(ROCKY_ERROR), {"exit_code": 0, "stdout": "enabled"}],
            [error(ROCKY_ERROR), {"exit_code": 0, "stdout": "disabled-signed\nother"}],
            [error(ROCKY_ERROR), SIGNED, error(ROCKY_ERROR)],
            [error(ROCKY_ERROR), SIGNED, error("GPG check FAILED")],
            [error(ROCKY_ERROR), SIGNED, error(UNAVAILABLE.replace("powertools", "epel"))],
            [error(ROCKY_ERROR), SIGNED, error(UNAVAILABLE + "\nGPG check FAILED")],
            [error(ROCKY_ERROR), SIGNED, error(UNAVAILABLE + "\nAVC: denied { write }")],
            [error(ROCKY_ERROR), SIGNED, error("permission denied")],
            [error(ROCKY_ERROR), TimeoutError("private-host")],
            [error(ROCKY_ERROR), SIGNED, TimeoutError("private-host")],
        ):
            with self.subTest(evidence=evidence):
                result = solver.preflight(host(*evidence), HOST, COMMAND)
                self.assertEqual(result["state"], "missing")
                self.assertEqual(result["temporary_repo"], "")
                self.assertNotIn("private-host", str(result))

    def test_unsupported_or_clean_profiles(self):
        session = host()
        for manager in ("apt", "yum", "pacman", "zypper", ""):
            self.assertEqual(solver.preflight(session, {"manager": manager}, COMMAND)["state"], "unknown")
        self.assertEqual(solver.preflight(session, HOST, "")["state"], "unknown")
        session.exec.assert_not_called()
        session = host(error(TRANSACTION))
        self.assertEqual(solver.preflight(session, HOST, COMMAND)["state"], "ok")
        session.exec.assert_called_once()
        session = host(error(ROCKY_ERROR))
        result = solver.preflight(session, dict(HOST, distro="fedora"), COMMAND)
        self.assertFalse(result["temporary_repo"])
        session.exec.assert_called_once()

    def test_nonroot_only_uses_an_already_active_admin_lease(self):
        user = dict(HOST, uid="1000")
        session = host(error("unprivileged"))
        session.status.return_value = {"admin_active": False}
        self.assertEqual(solver.preflight(session, user, COMMAND)["state"], "unknown")
        session.admin_exec.assert_not_called()
        session.status.return_value = {"admin_active": True}
        session.admin_exec.side_effect = [error(ROCKY_ERROR), SIGNED, error(UNAVAILABLE)]
        result = solver.preflight(session, user, COMMAND)
        self.assertEqual(result["temporary_repo"], "powertools")
        self.assertEqual(session.admin_exec.call_count, 3)
        for call in session.admin_exec.call_args_list:
            self.assertEqual(call.kwargs, {"use_lease_secret": True})
        session.exec.assert_called_once()
        session = host(error(TRANSACTION))
        session.kind = "adb"
        self.assertEqual(solver.preflight(session, user, COMMAND)["state"], "ok")
        session.admin_exec.assert_not_called()

    def test_el9_web_assets_are_not_in_crb(self):
        session = host(error(ROCKY_ERROR))
        result = solver.preflight(session, dict(HOST, release="9.5"), COMMAND)
        self.assertIn("AppStream", result["hint"])
        self.assertFalse(result["temporary_repo"])
        session.exec.assert_called_once()
        for final, candidate in ((TRANSACTION, "crb"), (UNAVAILABLE, "")):
            session = host(error(OTHER), SIGNED, error(final))
            result = solver.preflight(session, dict(HOST, release="9.5"), COMMAND)
            self.assertEqual(result["temporary_repo"], candidate)

    def test_failure_hints_are_allowlisted(self):
        raw = ROCKY_ERROR + """
 - nothing provides unknown-package needed by xpra
 - nothing provides secret
 - nothing provides web-assets-filesystem;evil needed by xpra
 - nothing provides https://username:password@example.invalid/private
 - nothing provides js-jquery
"""
        for instance in [raw, error(raw), {"stdout": raw, "stderr": raw}]:
            result = solver.parse_failure(instance)
            self.assertEqual(result["missing"], ["web-assets-filesystem", "js-jquery"])
            self.assertFalse(result["temporary_repo"])
            for token in ("evil", "password", "secret", "example.invalid", "unknown-package", "username"):
                self.assertNotIn(token, json.dumps(result))
        self.assertEqual(solver.parse_failure("no match for argument: xterm")["missing"], ["xterm"])
        self.assertEqual(solver.parse_failure("nothing provides private_id")["missing"], [])
        self.assertEqual(solver.parse_failure("GPG check FAILED\n" + raw)["state"], "unknown")
        self.assertIn("SELinux", solver.parse_failure("avc: denied { write }")["hint"])
        result = solver.preflight(host(TimeoutError("private_host")), HOST, COMMAND)
        self.assertEqual(result["state"], "unknown")
        self.assertNotIn("private_host", str(result))

    def test_only_exact_plan_and_repo_arguments(self):
        names = COMMAND.split(" install ")[1]
        for repo in ("powertools", "crb"):
            built = solver.with_repo(COMMAND, repo)
            self.assertEqual(built, f"/usr/bin/dnf --enablerepo={repo} --setopt={repo}.gpgcheck=1 -y install {names}")
        for repo in (None, "", [], "unknown", "powertools,epel", "powertools;bad", "*", "-h"):
            with self.assertRaises(ValueError):
                solver.with_repo(COMMAND, repo)
        session = host()
        for bad in (COMMAND + "\n", COMMAND + " xpra", COMMAND + " fake",
                    COMMAND + ";invalid", COMMAND + " --nogpgcheck", "/usr/bin/dnf -y install ",
                    COMMAND.replace("dnf", "yum"), COMMAND.replace("xpra", "$(malicious)")):
            with self.assertRaises(ValueError):
                solver.with_repo(bad, "powertools")
            with self.assertRaises(ValueError):
                solver.preflight(session, HOST, bad)
        session.exec.assert_not_called()


if __name__ == "__main__":
    unittest.main()
