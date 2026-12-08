"""Tests that ending a session closes every browser and erases its sign-ins.

A fake home folder holds made-up Chrome and Firefox profiles, and a copy of
Python under a made-up name stands in for a running browser, so the real
browsers on the computer running the tests are never touched.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import browser_reset  # noqa: E402

FAKE_NAME = "mkauth-fakebrowser"


def write(path, text="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


class BrowserResetTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        patches = [
            mock.patch.object(browser_reset.sys, "platform", "linux"),
            mock.patch.dict(os.environ, {"HOME": self.home, "MAKERAUTH_CLEAR_BROWSERS": "1"}),
            mock.patch.object(browser_reset, "process_names", return_value={FAKE_NAME}),
            mock.patch.object(browser_reset, "CLOSE_WAIT_SECONDS", 2),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.chrome = os.path.join(self.home, ".config", "google-chrome")
        self.firefox = os.path.join(self.home, ".mozilla", "firefox", "abcd.default-release")

    def path(self, *parts):
        return os.path.join(*parts)

    def start_fake_browser(self):
        if sys.platform == "win32":
            self.skipTest("The fake browser relies on Linux process names.")
        fake = os.path.join(self.home, FAKE_NAME)
        os.symlink(sys.executable, fake)
        process = subprocess.Popen([fake, "-c", "import time; time.sleep(60)"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        deadline = time.time() + 5
        while time.time() < deadline and not browser_reset._own_browsers():
            time.sleep(0.05)
        return process

    def test_logins_are_erased_and_bookmarks_kept(self):
        default = self.path(self.chrome, "Default")
        for name in ("Cookies", "Cookies-journal", "Login Data", "Web Data", "History", "Bookmarks",
                     "Network/Cookies", "Local Storage/leveldb/000003.log", "Sessions/Session_1"):
            write(self.path(default, name))
        write(self.path(self.chrome, "Profile 2", "Cookies"))
        write(self.path(default, "Preferences"), json.dumps({
            "account_info": [{"email": "member@example.com"}],
            "google": {"services": {"last_username": "member@example.com"}},
            "profile": {"exit_type": "Crashed", "name": "Station"},
            "bookmark_bar": {"show_on_all_tabs": True},
        }))
        write(self.path(self.chrome, "Local State"), json.dumps({
            "profile": {"info_cache": {"Default": {"name": "Station", "user_name": "member@example.com",
                                                   "gaia_name": "A Member"}}},
        }))
        for name in ("cookies.sqlite", "cookies.sqlite-wal", "logins.json", "key4.db", "sessionstore.jsonlz4",
                     "places.sqlite", "storage/default/x"):
            write(self.path(self.firefox, name))

        self.assertTrue(browser_reset.reset())

        left = sorted(os.listdir(default))
        self.assertEqual(["Bookmarks", "Preferences"], left)
        self.assertFalse(os.path.exists(self.path(self.chrome, "Profile 2", "Cookies")))
        with open(self.path(default, "Preferences"), encoding="utf-8") as handle:
            preferences = json.load(handle)
        self.assertNotIn("member@example.com", json.dumps(preferences))
        self.assertEqual("Normal", preferences["profile"]["exit_type"])
        self.assertEqual("Station", preferences["profile"]["name"])
        self.assertTrue(preferences["bookmark_bar"]["show_on_all_tabs"])
        with open(self.path(self.chrome, "Local State"), encoding="utf-8") as handle:
            local_state = json.load(handle)
        self.assertEqual({"name": "Station"}, local_state["profile"]["info_cache"]["Default"])
        self.assertEqual(["places.sqlite"], sorted(os.listdir(self.firefox)))

    def test_open_browsers_are_closed(self):
        process = self.start_fake_browser()
        self.assertEqual(1, len(browser_reset._own_browsers()))
        browser_reset.reset()
        self.assertIsNotNone(process.poll())

    def test_other_programs_are_left_alone(self):
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        browser_reset.reset()
        self.assertIsNone(other.poll())

    def test_nothing_to_clean_is_harmless(self):
        self.assertTrue(browser_reset.reset())

    def test_damaged_preferences_are_left_alone(self):
        write(self.path(self.chrome, "Default", "Preferences"), "{not json")
        browser_reset.reset()
        with open(self.path(self.chrome, "Default", "Preferences"), encoding="utf-8") as handle:
            self.assertEqual("{not json", handle.read())

    def test_off_by_default_except_on_windows(self):
        with mock.patch.dict(os.environ, {"MAKERAUTH_CLEAR_BROWSERS": ""}):
            self.assertFalse(browser_reset.enabled())
            write(self.path(self.chrome, "Default", "Cookies"))
            self.assertFalse(browser_reset.reset())
            self.assertTrue(os.path.exists(self.path(self.chrome, "Default", "Cookies")))
            with mock.patch.object(browser_reset.sys, "platform", "win32"):
                self.assertTrue(browser_reset.enabled())
                with mock.patch.dict(os.environ, {"MAKERAUTH_CLEAR_BROWSERS": "0"}):
                    self.assertFalse(browser_reset.enabled())


if __name__ == "__main__":
    unittest.main()
