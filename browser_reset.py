"""Closes every browser and erases its sign-ins when a session ends.

station_browser cleans up the pages this app opens. Members also open their own
browser to fetch a file from email or Drive, and that login stayed behind for
the next person (JR 12-08). So at the end of every session, and when the login
screen starts in case the app stopped first:

- every Chrome, Edge, Brave, Chromium and Firefox window of this account closes,
- each profile loses what can hold a login or show someone's activity: cookies,
  saved passwords, autofill, open tabs, site storage, history and cache, and the
  name of any account signed in to the browser itself.

Bookmarks, settings and extensions stay, so staff set-up survives and the
browser doesn't greet each member with its first-run screens.

It runs only on Windows, where stations run, because on anyone else's computer
it would close their browser and sign them out of everything. Set
MAKERAUTH_CLEAR_BROWSERS=0 to turn it off on a station, or =1 to turn it on
elsewhere.
"""
import glob
import json
import os
import shutil
import subprocess
import sys

import psutil

CLOSE_WAIT_SECONDS = 5

WINDOWS_PROCESSES = {"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"}
OTHER_PROCESSES = {"chrome", "google-chrome", "chromium", "chromium-browser", "msedge", "brave", "firefox",
                   "firefox-bin"}

# Inside each Chromium profile folder (Default, Profile 1, ...).
CHROMIUM_ERASE = [
    "Cookies*", "Network", "Extension Cookies*", "Trust Tokens*",
    "Login Data*", "Web Data*", "Account Web Data*", "Accounts",
    "Sessions", "Current Session", "Current Tabs", "Last Session", "Last Tabs",
    "Local Storage", "Session Storage", "IndexedDB", "Service Worker", "Storage", "File System", "databases",
    "Shared Storage*", "WebStorage",
    "History*", "Visited Links", "Top Sites*", "Shortcuts*", "Network Action Predictor*",
    "Cache", "Code Cache", "Google Profile*",
]
CHROMIUM_PROFILES = ["Default", "Profile *", "Guest Profile"]
# Preferences keys that name the account signed in to the browser itself.
CHROMIUM_ACCOUNT_KEYS = ["account_info", "account_tracker_service_last_update", "gaia_cookie", "signin", "sync"]

# Inside each Firefox profile folder. History shares places.sqlite with the
# bookmarks, so it stays.
FIREFOX_ERASE = [
    "cookies.sqlite*", "logins*.json", "key3.db", "key4.db", "signedInUser.json",
    "sessionstore*", "sessionCheckpoints.json", "storage", "webappsstore.sqlite*", "formhistory.sqlite*", "cache2",
]


def enabled():
    setting = os.environ.get("MAKERAUTH_CLEAR_BROWSERS", "").strip()
    if setting in ("0", "1"):
        return setting == "1"
    return sys.platform == "win32"


def process_names():
    return WINDOWS_PROCESSES if sys.platform == "win32" else OTHER_PROCESSES


def data_folders():
    """(kind, folder) for each place a browser keeps profiles on this computer."""
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        roaming = os.environ.get("APPDATA", "")
        chromium = [os.path.join(local, *parts, "User Data") for parts in (
            ("Google", "Chrome"), ("Microsoft", "Edge"), ("BraveSoftware", "Brave-Browser"), ("Chromium",))]
        firefox = [os.path.join(roaming, "Mozilla", "Firefox", "Profiles"),
                   os.path.join(local, "Mozilla", "Firefox", "Profiles")]
    else:
        home = os.path.expanduser("~")
        names = ["google-chrome", "chromium", "microsoft-edge", os.path.join("BraveSoftware", "Brave-Browser")]
        chromium = [os.path.join(home, base, name) for base in (".config", ".cache") for name in names]
        firefox = [os.path.join(home, ".mozilla", "firefox"), os.path.join(home, ".cache", "mozilla", "firefox")]
    return [("chromium", folder) for folder in chromium] + [("firefox", folder) for folder in firefox]


def _own_browsers():
    try:
        me = psutil.Process().username()
    except psutil.Error:
        return []
    names = process_names()
    found = []
    for process in psutil.process_iter(["name", "username"]):
        try:
            if (process.info["name"] or "").lower() in names and process.info["username"] == me:
                found.append(process)
        except (psutil.Error, OSError):
            continue
    return found


def close_browsers():
    """Ask every browser window of this account to close, then end any that don't."""
    processes = _own_browsers()
    if not processes:
        return
    if sys.platform == "win32":
        # Without /F, taskkill asks the windows to close, so the browser shuts
        # down cleanly and won't offer to restore the last session.
        for name in sorted({p.info["name"] for p in processes}):
            subprocess.run(["taskkill", "/IM", name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        for process in processes:
            try:
                process.terminate()
            except psutil.Error:
                pass
    _gone, alive = psutil.wait_procs(processes, timeout=CLOSE_WAIT_SECONDS)
    for process in alive:
        try:
            process.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(alive, timeout=CLOSE_WAIT_SECONDS)


def _erase(folder, patterns):
    for pattern in patterns:
        for path in glob.glob(os.path.join(glob.escape(folder), pattern)):
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    os.remove(path)
                except OSError:
                    pass  # Locked on Windows; the next start tries again.


def _edit_json(path, change):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or not change(data):
        return
    temporary = path + ".makerauth"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(temporary, path)
    except OSError:
        pass


def _forget_account(preferences):
    changed = False
    for key in CHROMIUM_ACCOUNT_KEYS:
        if key in preferences:
            del preferences[key]
            changed = True
    services = (preferences.get("google") or {}).get("services")
    if isinstance(services, dict) and services:
        preferences["google"]["services"] = {}
        changed = True
    # A browser that was ended rather than closed would offer to restore.
    profile = preferences.setdefault("profile", {})
    if isinstance(profile, dict) and (profile.get("exit_type") != "Normal" or profile.get("exited_cleanly") is not True):
        profile["exit_type"] = "Normal"
        profile["exited_cleanly"] = True
        changed = True
    return changed


def _forget_profile_names(local_state):
    """The profile picker shows the signed-in account's name and email."""
    changed = False
    cache = ((local_state.get("profile") or {}).get("info_cache")) or {}
    for entry in cache.values():
        if not isinstance(entry, dict):
            continue
        for key in [k for k in entry if k.startswith("gaia_") or k in ("user_name", "hosted_domain")]:
            del entry[key]
            changed = True
    return changed


def erase_signins():
    for kind, root in data_folders():
        if not os.path.isdir(root):
            continue
        if kind == "chromium":
            for pattern in CHROMIUM_PROFILES:
                for profile in glob.glob(os.path.join(glob.escape(root), pattern)):
                    _erase(profile, CHROMIUM_ERASE)
                    _edit_json(os.path.join(profile, "Preferences"), _forget_account)
            _edit_json(os.path.join(root, "Local State"), _forget_profile_names)
        else:
            for profile in glob.glob(os.path.join(glob.escape(root), "*")):
                if os.path.isdir(profile):
                    _erase(profile, FIREFOX_ERASE)


def reset():
    """Close every browser and erase its sign-ins. Safe to call at any time."""
    if not enabled():
        return False
    close_browsers()
    erase_signins()
    return True
