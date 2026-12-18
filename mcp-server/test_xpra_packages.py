"""Offline Xpra package-manager probes and plan boundaries."""

import unittest

import xpra_packages
import xpra_support
from test_xpra_support import DEPS, OS, ROOT, Session


ROCKY = ROOT + """xauth terminal idle distro=rocky release=8.10 dnf epel
pkg=fluxbox=1.3.7-32.el8 pkg=icewm=3.9.0-3.el8 pkg=openbox=3.6.1-18.el8
pkg=python3-pillow=5.1.1-36.el8_10 pkg=xorg-x11-server-Xvfb=1.20.11-28.el8_10.8
pkg=xpra=4.4.6-1.el8 pkg=xterm=331-2.el8
"""


def check(probe, kind="ssh"):
    return xpra_support.check_xpra(Session(probe, kind=kind))


class PackagePlanTests(unittest.TestCase):
    def test_rocky_8_requires_separate_web_asset_consent(self):
        session = Session(ROCKY)
        result = xpra_support.check_xpra(session)
        self.assertEqual(("rocky", "8.10", "dnf", "4.4", "0"), tuple(
            result[name] for name in ("distro", "release", "manager", "version", "uid")))
        self.assertTrue(result["epel"])
        self.assertIn("已安装 EPEL", result["instructions"][0])
        self.assertIsNone(result["install"])
        self.assertEqual(result["unavailable"], ["xpra-html5"])
        plan = result["assetInstall"]
        self.assertEqual(plan["manager"], "dnf")
        self.assertEqual(plan["command"], "/usr/bin/dnf -y install xpra xorg-x11-server-Xvfb fluxbox python3-pillow")
        self.assertFalse(plan["adminRequired"])
        with self.assertRaisesRegex(ValueError, "安装方案"):
            xpra_support.install_xpra(session, plan_id=plan["id"])
        self.assertFalse(any(" install " in cmd for cmd, *_ in session.calls))
        for changed in ("release=8.11", "distro=almalinux", "uid=1001", "pkg=xpra=4.4.7-1.el8"):
            key = changed.rsplit("=", 1)[0]
            old = next(t for t in ROCKY.split() if t.startswith(key + "="))
            self.assertNotEqual(check(ROCKY.replace(old, changed))["assetInstall"]["id"], plan["id"])

    def test_html_only_plan_and_recheck(self):
        before = OS + "dnf distro=rocky version=4.4.6 xpra desktop Xvfb xauth fluxbox"
        result = check(before)
        self.assertTrue(result["assetInstall"]["adminRequired"])
        self.assertEqual(result["assetInstall"]["command"], "")
        self.assertIsNone(check(before, "adb")["assetInstall"])
        after = check(before + " html root=/usr/local/share/rda-xpra/www")
        self.assertEqual(after["state"], "ready")
        self.assertTrue(after["xvfb"])
        self.assertEqual(after["desktop"], "fluxbox")
        self.assertIsNone(after["assetInstall"])
        self.assertEqual(after["htmlRoot"], "/usr/local/share/rda-xpra/www")
        self.assertIn("--html=/usr/local/share/rda-xpra/www", " ".join(after["instructions"]))
        self.assertNotIn("secret", str(check(before + " html root=/secret")))

    def test_package_commands_and_missing_capabilities(self):
        for manager, command, fb, auth in (
            ("dnf", "/usr/bin/dnf -y install", "xorg-x11-server-Xvfb", "xorg-x11-xauth"),
            ("yum", "/usr/bin/yum -y install", "xorg-x11-server-Xvfb", "xorg-x11-xauth"),
            ("pacman", "/usr/bin/pacman -S --needed --noconfirm", "xorg-server-xvfb", "xorg-xauth"),
            ("zypper", "/usr/bin/zypper --non-interactive --no-refresh install", "xorg-x11-server-Xvfb", "xauth"),
        ):
            with self.subTest(manager=manager):
                packages = ["xpra", "xpra-html5", fb, auth, "fluxbox", "xterm"]
                output = OS + manager + " " + " ".join(f"pkg={p}=6.5.0" for p in packages)
                result = check(output)
                self.assertEqual(result["manager"], manager)
                self.assertIsNone(result["assetInstall"])
                plan = result["install"]
                self.assertTrue(plan["adminRequired"])
                self.assertEqual(plan["packages"], packages)
                self.assertEqual(plan["command"], command + " " + " ".join(packages))
                self.assertEqual(check(output + " terminal")["install"]["packages"], packages[:-1])
                self.assertIn("openbox", check(output.replace("fluxbox", "openbox"))["install"]["packages"])
                incomplete = check(output.replace(f"pkg={auth}=", "pkg=not-xauth="))
                self.assertIsNone(incomplete["install"])
                self.assertIsNone(incomplete["assetInstall"])
                self.assertEqual(incomplete["unavailable"], [auth])
                self.assertIn(manager.upper(), incomplete["instructions"][0])

    def test_exclude_unknown_versions_and_incomplete_repositories(self):
        for source in (ROCKY.replace("pkg=xpra=", "pkg=xpra-custom="),
                       ROCKY.replace("4.4.6-1.el8", "not-a-version"),
                       ROCKY.replace("4.4.6-1.el8", "3.1-1"),
                       ROCKY + " xpra desktop", ROCKY + " apt",
                       ROCKY.replace("pkg=xorg-x11-server-Xvfb=", "pkg=xvfb=")):
            with self.subTest(source=source):
                result = check(source)
                self.assertIsNone(result["install"])
                self.assertIsNone(result["assetInstall"])

    def test_package_output_cannot_add_flags_commands_or_extra_packages(self):
        original = check(ROCKY)["assetInstall"]
        poison = " pkg=xpra-html5=1;bad pkg=--force=10 pkg=evil=1 pkg=fluxbox=$(touch) pkg=--nodeps=3"
        self.assertEqual(check(ROCKY + poison)["assetInstall"], original)
        with self.assertRaisesRegex(ValueError, "未知"):
            xpra_packages._plan({"manager": "dnf"}, Session(), {}, ["--nogpgcheck"], False)
        self.assertIsNone(check(ROCKY.replace("pkg=xpra=4.4.6-1.el8", "pkg=xpra=4.4;bad"))["assetInstall"])

    def test_apt_legacy_and_modern_split_packages(self):
        mono = OS + "apt distro=ubuntu pkg=xpra=3.1-1build5 pkg=python3-pil=9.1-1 fluxbox Xvfb xauth"
        self.assertEqual(check(mono)["install"]["packages"], ["xpra", "python3-pil"])
        sid = OS + "apt distro=debian pkg=xpra=5.1.7+dfsg1-0.2 Xvfb xauth startxfce4"
        self.assertEqual(check(sid)["install"]["packages"], ["xpra"])
        split = sid + " pkg=xpra-server=5.1 pkg=xpra-x11=5.1 pkg=xpra-html5=22.1"
        self.assertEqual(check(split)["install"]["packages"], ["xpra", "xpra-server", "xpra-x11", "xpra-html5"])

    def test_manual_xorg_remains_detected_and_automatic_setup_uses_xvfb(self):
        manual = ROOT + DEPS.replace("Xvfb", "dummy")
        self.assertEqual(check(manual)["state"], "ready")
        auto = check(manual + "dnf pkg=xorg-x11-server-Xvfb=1.1")
        self.assertEqual(auto["state"], "missing")
        self.assertFalse(auto["xvfb"])
        self.assertEqual(auto["install"]["packages"], ["xorg-x11-server-Xvfb"])

    def test_cache_only_probes_and_distro_failures(self):
        script = xpra_packages.PACKAGE_PROBE
        self.assertNotIn("@", script)
        for expected in ("dnf -C -q --assumeno list", "yum -C -q list", "pacman -Si", "zypper --non-interactive --no-refresh",
                         "rpm -q --quiet epel-release"):
            self.assertIn(expected, script)
        for forbidden in ("--nogpgcheck", "--no-gpg-checks", " -Sy", " makecache", " addrepo", "install "):
            self.assertNotIn(forbidden, script)
        for failure, text in (("GPG check FAILED", "签名"), ("failed retrieving file", "下载失败"),
                              ("Unable to lock database", "管理器正忙"), ("Nothing provides", "依赖")):
            self.assertIn(text, xpra_support._failure({"stderr": failure}))


if __name__ == "__main__":
    unittest.main()
