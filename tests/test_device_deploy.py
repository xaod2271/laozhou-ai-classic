import hashlib
import importlib.machinery
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "deploy/pi"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


manage = load("pi_device_manage", TOOLS / "manage")
health = load("pi_device_health", TOOLS / "health.py")
pack = load("pi_device_build", TOOLS / "build_release.py")


session = load("pi_graphics_session", TOOLS / "graphical-session")
with patch.dict(sys.modules, {"health":health}):
    soak = load("pi_soak", TOOLS / "soak.py")


class DeviceDeploymentTests(unittest.TestCase):
    def test_verify_bytes_and_block_escape(self):
        with tempfile.TemporaryDirectory() as tree:
            root = Path(tree).resolve()
            asset = root / "asset"
            asset.write_bytes(b"fixture")
            sha = hashlib.sha256(b"fixture").hexdigest()
            manifest = root / "SHA256SUMS"
            manifest.write_text(f"{sha}  asset\n")
            self.assertEqual(manage.files(root), ["asset"])
            asset.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "verification failed"):
                manage.files(root)
            manifest.write_text(f"{sha}  ../asset\n")
            with self.assertRaisesRegex(ValueError, "Unsafe"):
                manage.files(root)

    def test_private_files_never_enter_package(self):
        with tempfile.TemporaryDirectory() as tree:
            root = Path(tree)
            for name in (*pack.BASE_FILES, "data/person.sqlite", ".env", "frontend/js/.key.js",
                         "assets/avatar/runtime/private.dat", "backend/private.env", "frontend/js/device-mouth.js"):
                p = root / name
                p.parent.mkdir(exist_ok=True, parents=True)
                p.touch()
            names = pack.members(root)
            self.assertIn("frontend/js/device-mouth.js", names)
            self.assertNotIn(".env", names)
            self.assertFalse(any("private" in key or ".key" in key or ".sqlite" in key for key in names))
            (root / "device/avatar/track.json").unlink()
            with self.assertRaisesRegex(ValueError,"missing release files"):
                pack.members(root)

    def test_usb_selection_and_duplicate_devices(self):
        def node(ident, **props):
            return {"id": ident, "info": {"props": props}}
        result = health.select_usb([
            node(14, **{"device.product.id": "0x4155", "device.vendor.id": "0x4c4a"}),
            node(22, **{"media.class":"Audio/Source","node.name":"alsa_input.usb-Logitech_C270"}),
            node(30, **{"media.class":"Audio/Sink", "device.id":"14"}),
            node(31, **{"media.class":"Audio/Source", "device.id":14}),
        ])
        self.assertEqual(result, {"Audio/Sink":30, "Audio/Source":31})

    def test_login_hook_round_trip_preserves_custom_desktop(self):
        with tempfile.TemporaryDirectory() as tree:
            root = Path(tree)
            release = root / "release"
            release.mkdir()
            current = root / "current"
            current.symlink_to(release)
            hook = root / "labwc/autostart"
            hook.parent.mkdir()
            original = b"#!/bin/sh\necho personal-desktop\n"
            hook.write_bytes(original)
            hook.chmod(0o751)
            with patch.multiple(manage, CURRENT=current,HOOK=hook,SAVED=root/"backup"), \
                 patch.object(manage.shutil,"which",return_value="/usr/bin/labwc"), patch.object(manage,"ctl"):
                manage.set_hook(True)
                manage.set_hook(True)
                self.assertIn(manage.MARK.encode(),hook.read_bytes())
                manage.set_hook(False)
                self.assertEqual(hook.read_bytes(), original)
                self.assertEqual(hook.stat().st_mode & 0o777,0o751)

    def test_failed_update_restores_previously_running_release(self):
        with tempfile.TemporaryDirectory() as tree:
            root = Path(tree)
            old = root / "v1"
            new = root / "v2"
            old.mkdir()
            new.mkdir()
            current = root / "current"
            current.symlink_to(old)
            with patch.multiple(manage, CURRENT=current, PREVIOUS=root/"previous"), \
                 patch.object(manage,"active",return_value=True), patch.object(manage,"ctl") as ctl, \
                 patch.object(manage,"wait_ready", side_effect=[RuntimeError("fault injected"),None]):
                with self.assertRaisesRegex(RuntimeError,"fault injected"):
                    manage.switch(new)
                self.assertEqual(current.resolve(),old.resolve())
                self.assertEqual(ctl.call_args_list[-1].args, ("restart",manage.KIOSK))
                self.assertFalse((root/"previous").exists())

    def test_only_expected_autologin_line_changes(self):
        original = b"[Seat:*]\nautologin-user=deviceuser\nautologin-session=rpd-labwc\nuser-session=rpd-labwc\n"
        got = session.changed(original, "deviceuser")
        self.assertEqual(got, original.replace(b"autologin-session=rpd-labwc", b"autologin-session=laozhou-device"))
        with self.assertRaisesRegex(ValueError, "existing LightDM"):
            session.changed(original, "other")
        with self.assertRaisesRegex(ValueError, "factory"):
            session.changed(original.replace(b"autologin-session=rpd-labwc",b"autologin-session=mine"), "deviceuser")

    def test_cpu_interval_and_unavailable_counts(self):
        self.assertIsNone(soak.cpu_util(None, (120, 60)))
        self.assertIsNone(soak.cpu_util((100, 50), (100, 50)))
        self.assertEqual(soak.cpu_util((100, 50), (120, 55)), 75)

    def test_initial_failed_start_deactivates_only_product_units(self):
        with tempfile.TemporaryDirectory() as tree:
            root = Path(tree)
            rel = root / "release"
            rel.mkdir()
            with patch.multiple(manage, CURRENT=root/"current",PREVIOUS=root/"previous"), \
                 patch.object(manage, "active",return_value=False), patch.object(manage,"ctl") as ctl, \
                 patch.object(manage.socket, "socket") as sock, \
                 patch.object(manage,"wait_ready",side_effect=RuntimeError("cold start failure")):
                sock.return_value.__enter__.return_value.connect_ex.return_value = 111
                with self.assertRaisesRegex(RuntimeError,"cold start failure"):
                    manage.switch(rel)
                self.assertFalse((root/"current").is_symlink())
                self.assertEqual(ctl.call_args_list[-1].args, ("disable","--now",manage.TIMER,manage.BACKEND))

    def test_shell_parses_and_local_origin_only(self):
        for name in ("autostart", "kiosk"):
            subprocess.run(["sh", "-n", TOOLS/name],check=True)
        browser = (TOOLS/"kiosk").read_text()
        self.assertIn("http://127.0.0.1:18866", browser)
        self.assertNotIn("--no-sandbox", browser)
        self.assertIn("device=1", browser)


if __name__ == "__main__":
    unittest.main()
