#!/usr/bin/env python3
"""
Convert Them All: the plugin.

A browser extension cannot run a program, so this does it. Firefox starts it,
talks to it over stdin and stdout, and stops it when the add-on disconnects.

The wire format is Firefox's: a 4 byte native-order length, then that many bytes
of UTF-8 JSON.

This file answers questions about the machine. It reports what it found; the
add-on decides what to say about it, because only the add-on knows which
platform's wording to show.

Every request may carry a tools object naming where yt-dlp and ffmpeg are. The
add-on offers that because a program downloaded from its own site lands in
Downloads and is not on the PATH, where this would otherwise be the only place
it looked.
"""

import errno
import itertools
import json
import math
import os
import re
import time
import urllib.request
import platform
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from collections import deque
from pathlib import Path

# The plugin's own version, semantic and its own: it ships on its own tag and
# moves at its own pace, so it is not the add-on's number. Raise the middle
# number when the add-on can ask for something new, and say so in "can" below
# as well, because that is what the add-on actually reads.
VERSION = "1.1.1"

# What this used to be, and what an add-on from before semantic versioning
# still looks for: a bare number, refusing to answer anything to a report
# without one. Kept so a plugin updated before the add-on does not brick it.
# 7 was the last of them.
LEGACY_VERSION = 7

TOOL_TIMEOUT = 15

# yt-dlp is told to mark its own lines, so progress and the final path can be
# picked out of everything else it prints.
PROGRESS_MARK = "CTAPROG|"
FILE_MARK = "CTAFILE|"

# Enough of the tail to explain a failure, not enough to flood the add-on.
TAIL_LINES = 40

# Reading what a video offers is quick, but not instant on a slow site.
PROBE_TIMEOUT = 60

# What the add-on is allowed to ask for. It sends intent, never arguments: a
# page's content reaches this through the context menu, so the same boundary
# that stops a URL becoming an option has to hold for the options themselves.
CONTAINERS = ("webm", "mp4", "mp3")
HEIGHTS = (2160, 1440, 1080, 720, 480, 360)
RATES = (30, 60)
VCODECS = ("av01", "vp9", "avc1")
METHODS = ("repackage", "compatible")

# What a conversion may be asked for. Same rule as the download side: the
# add-on sends intent and this file builds the arguments, so a name that
# arrived from a web page can never become an ffmpeg option.
#
# Each entry is the extension it writes and the arguments that write it. An
# audio target drops any video stream, because the file it came out of may
# have had one.
AUDIO_BITRATES = (320, 256, 192, 160, 128, 96, 64)
GIF_FPS = (5, 10, 12, 15, 20, 25)
GIF_WIDTHS = (240, 320, 480, 640, 800)
GIF_COLORS = (64, 128, 256)
GIF_DITHER = {"bayer": "bayer:bayer_scale=5", "diffusion": "sierra2_4a", "none": "none"}
GIF_REPEAT = {"forever": 0, "once": -1}
# A cut can start anywhere in a long film, but asking for an hour of GIF is a
# mistake rather than an intention.
MAX_START = 24 * 60 * 60
MAX_LENGTH = 10 * 60

CONVERSIONS = {
    "mp3": {"ext": "mp3", "args": ["-vn", "-c:a", "libmp3lame"], "bitrate": True},
    "m4a": {"ext": "m4a", "args": ["-vn", "-c:a", "aac"], "bitrate": True},
    # A GIF is pictures and no sound, cut to a range, scaled, and with a
    # palette worked out from the clip itself: the default palette is what
    # makes a bad GIF look like a broken one.
    "gif": {"ext": "gif", "range": True, "gif": True},
    # Re-encodes. veryfast because this is somebody's own computer and the
    # alternative is a progress bar that never moves.
    "mp4": {"ext": "mp4", "range": True, "args": [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
        "-movflags", "+faststart"]},
    "webm": {"ext": "webm", "range": True, "args": [
        "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "34", "-row-mt", "1",
        "-c:a", "libopus", "-b:a", "128k"]},
}

# A conversion of a long file is not instant, and nothing about it is
# predictable enough to guess at: an hour of audio is minutes of work.
CONVERT_TIMEOUT = 3600
BITRATES = ("320", "256", "192", "128", "96")

# SponsorBlock is a YouTube-only postprocessor fed by a volunteer database, so
# only the plainly sponsored segments are cut: intros and filler are somebody
# else's judgement and are left alone.
SPONSOR_CATEGORIES = "sponsor"

# Picks streams mp4 can always hold, which is what costs resolution on sites
# that keep their best picture in AV1 or VP9.
COMPATIBLE = "bv*[vcodec^=avc1]+ba[acodec^=mp4a]/b[ext=mp4]/b"

# yt-dlp writes VP9 as both vp9 and vp09 depending on the source, and they are
# the same thing to anyone reading the panel.
CODEC_FAMILIES = {"vp09": "vp9", "h264": "avc1", "avc3": "avc1"}

# The running yt-dlp, so it can be stopped when Firefox lets go of the helper.
child = None


def read_exact(size):
    # Unbuffered reads let the GIF cancellation listener wait for a message
    # without holding Python's buffered-stdin lock during process shutdown.
    data = bytearray()
    while len(data) < size:
        chunk = os.read(sys.stdin.fileno(), min(size - len(data), 65536))
        if not chunk:
            break
        data.extend(chunk)
    return data


def read_message():
    raw = read_exact(4)
    if len(raw) < 4:
        return None
    (length,) = struct.unpack("@I", raw)
    body = read_exact(length)
    if len(body) < length:
        return None
    return json.loads(body.decode("utf-8"))


def write_message(message):
    body = json.dumps(message).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("@I", len(body)))
    sys.stdout.buffer.write(body)
    sys.stdout.buffer.flush()


def run(command):
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=TOOL_TIMEOUT,
        shell=False,
    )


# What these programs are called once they have been downloaded. yt-dlp ships
# one file per platform under its own name, and the Windows ffmpeg builds
# unpack into a folder with bin/ffmpeg.exe inside it.
DOWNLOAD_NAMES = {
    "yt-dlp": ("yt-dlp.exe", "yt-dlp_x86.exe", "yt-dlp_min.exe",
               "yt-dlp_linux", "yt-dlp_macos", "yt-dlp"),
    "ffmpeg": ("ffmpeg.exe", "ffmpeg"),
}

# How far into the Downloads folder to look, and how much of it to read. A
# Downloads folder can hold years of rubbish, and this runs on every ping.
#
# Five, because of what unzipping really does on Windows. The ffmpeg build is
# a zip holding a folder of the same name, and "Extract All" puts that inside
# a folder it names after the zip, so the program ends up at
#
#   Downloads/ffmpeg-master-latest-win64-gpl
#           /ffmpeg-master-latest-win64-gpl/bin/ffmpeg.exe
#
# which is four levels down. Three was not enough, and five leaves room for
# one more surprise of the same kind.
SEARCH_DEPTH = 5
SEARCH_LIMIT = 4000


def runnable(place):
    """A file that can actually be started, which on Unix means the bit is set."""
    return place.is_file() and os.access(place, os.X_OK)


def worth_opening(folder, name, depth):
    """Whether to look inside a folder, which is what keeps this quick.

    Everything directly in Downloads is opened, because that is where a file
    lands. Below that only two kinds are followed: a folder named after the
    program, which is how an ffmpeg build arrives, and bin, which is where
    that build keeps the program. A Downloads folder full of holiday photos
    is read once and left alone.
    """
    if depth == 0:
        return True
    low = folder.name.lower()
    return low.startswith(name.lower()) or low == "bin"


def search_downloads(name):
    """Look for a downloaded copy where it would be: the Downloads folder.

    Someone who follows a download link ends up with yt-dlp.exe in Downloads
    and nothing on their PATH. Finding it there is the difference between the
    add-on working and the add-on telling them to go and edit their PATH.

    Breadth first, so the shallowest copy wins: a loose yt-dlp.exe beats one
    inside a folder from last year.
    """
    root = downloads_folder()
    if not root.is_dir():
        return None
    wanted = DOWNLOAD_NAMES.get(name, (name,))
    queue = [(root, 0)]
    seen = 0

    while queue:
        folder, depth = queue.pop(0)
        try:
            here = sorted(folder.iterdir())
        except OSError:
            continue
        seen += len(here)
        if seen > SEARCH_LIMIT:
            return None

        for place in here:
            if place.name in wanted and runnable(place):
                return str(place)
        if depth >= SEARCH_DEPTH:
            continue
        for place in here:
            if place.is_dir() and worth_opening(place, name, depth):
                queue.append((place, depth + 1))
    return None


def given(paths, name):
    """A path the user set in Settings, when it is really there.

    A downloaded yt-dlp.exe sits in Downloads and is not on the PATH, so the
    add-on offers somewhere to say where it is. Anything that is not an
    existing file is ignored rather than refused: the PATH may still have one,
    and a stale setting should not break what works.
    """
    # The program is called yt-dlp and the setting is called ytdlp. Asking for
    # both spellings keeps one dash from quietly undoing the whole feature,
    # which is what it did the first time.
    table = paths or {}
    wanted = table.get(name) or table.get(name.replace("-", ""))
    if not wanted:
        return None
    place = Path(str(wanted)).expanduser()
    return str(place) if place.is_file() else None


def locate(name, paths=None):
    """Where a program is, and how it was found.

    What the user set wins, then the PATH, then a copy sitting in Downloads.
    That last one is a guess, so it is reported as one.
    """
    wanted = given(paths, name)
    if wanted:
        return wanted, "set"
    found = shutil.which(name)
    if found:
        return found, "path"
    downloaded = search_downloads(name)
    if downloaded:
        return downloaded, "downloads"
    return None, "missing"


def tool(name, args, pick, paths=None):
    """Where a tool is and which version it is, or why it is not usable."""
    path, source = locate(name, paths)
    if not path:
        return {"found": False}
    try:
        result = run([path] + args)
    except (OSError, subprocess.SubprocessError) as error:
        return {"found": True, "path": path, "broken": str(error)}
    text = result.stdout.strip() or result.stderr.strip()
    return {"found": True, "path": path, "version": pick(text),
            "source": source, "configured": source == "set"}


def first_word_after(text, marker):
    parts = text.split()
    for index, word in enumerate(parts):
        if word == marker and index + 1 < len(parts):
            return parts[index + 1]
    return text.splitlines()[0] if text else ""


# Report Node first because it is the runtime the add-on recommends.
JS_RUNTIMES = ("node", "deno", "bun")

# Which releases exist, asked once a day. yt-dlp ships every few weeks, so
# counting days since a release says nothing useful: being on the newest one
# must look the same whether it came out yesterday or last month.
RELEASES_URL = "https://api.github.com/repos/yt-dlp/yt-dlp/releases?per_page=8"
RELEASES_TTL = 24 * 60 * 60
RELEASES_TIMEOUT = 5


def windows_runtime_folders():
    """Read the saved PATH in case Firefox inherited it before Node was installed."""
    import winreg

    variables = {key.lower(): value for key, value in os.environ.items()}
    paths = [variables.get("path", "")]
    keys = (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, r"Environment"),
    )
    for hive, key in keys:
        try:
            with winreg.OpenKey(hive, key) as handle:
                count = winreg.QueryInfoKey(handle)[1]
                for index in range(count):
                    try:
                        name, value, kind = winreg.EnumValue(handle, index)
                    except OSError:
                        continue
                    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                        continue
                    if name.lower() == "path":
                        paths.append(value)
                    else:
                        variables[name.lower()] = value
        except OSError:
            continue

    for path in paths:
        # Saved PATH entries may use variables such as %NVM_SYMLINK%.
        for _ in range(8):
            expanded = re.sub(r"%([^%]+)%", lambda item: variables.get(item[1].lower(), item[0]), path)
            if expanded == path:
                break
            path = expanded
        for entry in path.split(";"):
            if entry := entry.strip().strip('"').strip():
                folder = Path(entry)
                if folder.is_absolute():
                    yield folder

    # The official installer can leave its install location out of PATH.
    for variable in ("programw6432", "programfiles", "programfiles(x86)"):
        if root := variables.get(variable):
            folder = Path(root) / "nodejs"
            if folder.is_absolute():
                yield folder


def runtime_in_folders(name, folders):
    for folder in folders:
        candidate = folder / (name + ".exe")
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return None


def installed_js_runtimes():
    folders = list(dict.fromkeys(windows_runtime_folders())) if sys.platform == "win32" else None
    for name in JS_RUNTIMES:
        found = shutil.which(name) if folders is None else runtime_in_folders(name, folders)
        if found:
            yield name, os.path.abspath(found)


def js_runtime():
    for name, path in installed_js_runtimes():
        return {"found": True, "name": name, "path": path}
    return {"found": False}


def runtime_args(ytdlp):
    runtimes = list(installed_js_runtimes())
    if not runtimes:
        return []
    # Check the installed build itself so old builds and backports keep working.
    try:
        help_text = run([ytdlp, "--no-config", "--help"])
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return []
    if help_text.returncode or not re.search(r"(?m)^\s*--js-runtimes[ \t]+", help_text.stdout):
        return []

    # Let yt-dlp apply its own version requirements and choose a usable runtime.
    args = []
    for name, path in runtimes:
        args.extend(["--js-runtimes", f"{name}:{path}"])
    return args


def cache_file():
    root = os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    folder = Path(root) / "convert-them-all"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "releases.json"


def read_cache():
    try:
        cached = json.loads(cache_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if time.time() - cached.get("checked", 0) > RELEASES_TTL:
        return None
    return cached


def fetch_releases():
    request = urllib.request.Request(
        RELEASES_URL,
        headers={"Accept": "application/vnd.github+json",
                 "User-Agent": "convert-them-all"},
    )
    with urllib.request.urlopen(request, timeout=RELEASES_TIMEOUT) as answer:
        body = json.loads(answer.read().decode("utf-8"))
    tags = [entry.get("tag_name", "") for entry in body
            if not entry.get("prerelease") and entry.get("tag_name")]
    return [tag for tag in tags if tag]


def releases():
    """The known release tags, newest first. Cached, and never fatal."""
    cached = read_cache()
    if cached:
        return {"tags": cached.get("tags", []), "checked": cached["checked"],
                "fresh": False}
    try:
        tags = fetch_releases()
    except Exception as error:  # noqa: BLE001 - offline is normal, not fatal
        stale = None
        try:
            stale = json.loads(cache_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stale = None
        return {"tags": (stale or {}).get("tags", []), "error": str(error),
                "checked": (stale or {}).get("checked", 0), "fresh": False}
    checked = time.time()
    try:
        cache_file().write_text(
            json.dumps({"tags": tags, "checked": checked}), encoding="utf-8")
    except OSError:
        pass
    return {"tags": tags, "checked": checked, "fresh": True}


def install_kind(path):
    """How yt-dlp got here, which decides how it is updated.

    Guessed from where it sits and what it is, because the only certain test,
    running the updater, would do the updating.
    """
    if not path:
        return "unknown"
    place = Path(path)
    text = str(place)
    home = str(Path.home())

    if "homebrew" in text or text.startswith("/opt/homebrew"):
        return "brew"
    if (Path.home() / ".local/share/pipx/venvs/yt-dlp").is_dir():
        return "pipx"
    if "WinGet" in text or "winget" in text:
        return "winget"
    if any(Path(p).is_dir() for p in
           Path.home().glob(".local/lib/python3*/site-packages/yt_dlp*.dist-info")):
        return "pip"
    if text.startswith(("/usr/bin", "/bin", "/usr/sbin")):
        return "system"
    if text.startswith(home):
        # A zipapp or a standalone build, both of which update themselves.
        return "self"
    return "unknown"


def downloads_folder():
    """The usual place, without assuming English folder names on Linux."""
    configured = os.environ.get("XDG_DOWNLOAD_DIR")
    if configured:
        return Path(os.path.expandvars(configured)).expanduser()
    dirs = Path.home() / ".config" / "user-dirs.dirs"
    if dirs.is_file():
        try:
            for line in dirs.read_text(encoding="utf-8").splitlines():
                if line.startswith("XDG_DOWNLOAD_DIR="):
                    value = line.split("=", 1)[1].strip().strip('"')
                    return Path(os.path.expandvars(value.replace("$HOME", str(Path.home()))))
        except OSError:
            pass
    return Path.home() / "Downloads"


def folder_state(path):
    folder = Path(path)
    state = {"path": str(folder), "exists": folder.is_dir()}
    state["writable"] = state["exists"] and os.access(folder, os.W_OK)
    return state


def ytdlp_report(paths=None):
    found = tool("yt-dlp", ["--version"],
                 lambda text: text.splitlines()[0].strip(), paths)
    if found.get("found"):
        found["install"] = install_kind(found.get("path"))
        # A file the user pointed at updates itself or is replaced by hand;
        # whatever package manager is on the machine did not put it there.
        if found.get("configured"):
            found["install"] = "self"
    return found


def report(paths=None):
    return {
        "type": "report",
        "version": VERSION,
        "host": LEGACY_VERSION,
        # What this helper can be asked for, by name. The add-on reads this
        # rather than comparing version numbers, so a helper from before a
        # feature shuts that feature alone instead of being called out of date
        # and taking video downloads with it.
        "can": {"convert": True, "name": True, "videoTrim": True, "videoGif": True},
        "platform": sys.platform,
        "machine": platform.machine(),
        "python": platform.python_version(),
        "home": str(Path.home()),
        "ytdlp": ytdlp_report(paths),
        "ffmpeg": tool("ffmpeg", ["-version"],
                       lambda text: first_word_after(text, "version"), paths),
        "jsruntime": js_runtime(),
        "releases": releases(),
        "downloads": folder_state(downloads_folder()),
    }


def stop_child(*_):
    """Firefox kills the helper when the add-on disconnects; take yt-dlp along."""
    stop_process(child)
    sys.exit(0)


def stop_process(process):
    if process is None:
        return
    try:
        if getattr(process, "cta_windows_job", None):
            process.cta_windows_job.stop()
        elif getattr(process, "cta_process_group", False):
            os.killpg(process.pid, signal.SIGKILL)
        elif process.poll() is None:
            process.terminate()
    except ProcessLookupError:
        pass


def wanted_url(url):
    """Only the web. A file: or data: address would be someone else's file."""
    try:
        parsed = urllib.parse.urlparse(str(url))
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return str(url)


def wanted_folder(path):
    """Inside the user's home, resolved first so no link leads out of it."""
    home = Path.home().resolve()
    try:
        folder = Path(path).expanduser().resolve()
    except (OSError, RuntimeError) as error:
        return None, str(error)
    if folder != home and home not in folder.parents:
        return None, f"{folder} is outside your home folder."
    if not folder.is_dir():
        return None, f"{folder} does not exist."
    if not os.access(folder, os.W_OK):
        return None, f"{folder} cannot be written to."
    return folder, None


def one_of(value, allowed, name):
    if value is None or value == "":
        return None
    for candidate in allowed:
        if str(value) == str(candidate):
            return candidate
    raise ValueError(f"{name} cannot be {value!r}")


def format_args(choice):
    """Turn what was chosen into yt-dlp arguments, refusing anything else."""
    choice = choice if isinstance(choice, dict) else {}
    container = one_of(choice.get("container"), CONTAINERS, "container") or "webm"

    if container == "mp3":
        args = ["--extract-audio", "--audio-format", "mp3"]
        bitrate = one_of(choice.get("bitrate"), BITRATES, "bitrate")
        if bitrate:
            args += ["--audio-quality", f"{bitrate}K"]
        if choice.get("keepVideo"):
            args.append("--keep-video")
        return args

    # A preference, not a filter: the nearest below is taken when the exact one
    # does not exist, so asking for 2160p on a small video still downloads it.
    sort = []
    height = one_of(choice.get("height"), HEIGHTS, "height")
    if height:
        sort.append(f"res:{height}")
    rate = one_of(choice.get("fps"), RATES, "fps")
    if rate:
        sort.append(f"fps:{rate}")
    vcodec = one_of(choice.get("vcodec"), VCODECS, "vcodec")
    if vcodec:
        sort.append(f"vcodec:{vcodec}")

    args = ["--format-sort", ",".join(sort)] if sort else []

    if choice.get("sponsorblock"):
        args += ["--sponsorblock-remove", SPONSOR_CATEGORIES]

    if container == "webm":
        # Not every pair fits webm; mkv takes whatever is left over.
        return args + ["--merge-output-format", "webm/mkv"]

    method = one_of(choice.get("method"), METHODS, "method") or "repackage"
    if method == "compatible":
        return args + ["--format", COMPATIBLE, "--merge-output-format", "mp4"]
    # Lossless container change, which fails when mp4 cannot hold the codecs.
    return args + ["--remux-video", "mp4"]


def probe(message):
    """What this video actually offers, so the panels can grey what it lacks."""
    url = wanted_url(message.get("url", ""))
    if not url:
        return {"type": "error", "reason": "bad-url",
                "detail": "Only http and https addresses can be read."}

    ytdlp, _ = locate("yt-dlp", message.get("tools"))
    if not ytdlp:
        return {"type": "error", "reason": "no-ytdlp",
                "detail": "yt-dlp is not installed, or not on the PATH."}

    try:
        done = subprocess.run(
            [ytdlp, "--no-config", "--no-warnings", "--no-playlist", "-J", *runtime_args(ytdlp), "--", url],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT, shell=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return {"type": "error", "reason": "probe-failed", "detail": str(error)}

    if done.returncode != 0:
        tail = (done.stderr or "").strip().splitlines()[-TAIL_LINES:]
        return {"type": "error", "reason": "probe-failed", "detail": "\n".join(tail)}

    try:
        info = json.loads(done.stdout)
    except ValueError as error:
        return {"type": "error", "reason": "probe-failed", "detail": str(error)}

    heights, rates, codecs, mp4_heights = set(), set(), set(), set()
    for form in info.get("formats") or []:
        vcodec = (form.get("vcodec") or "none").split(".")[0]
        if vcodec == "none":
            continue
        vcodec = CODEC_FAMILIES.get(vcodec, vcodec)
        height = form.get("height")
        if height:
            heights.add(int(height))
            if vcodec == "avc1":
                mp4_heights.add(int(height))
        if form.get("fps"):
            rates.add(int(round(form["fps"])))
        codecs.add(vcodec)

    return {
        "type": "formats",
        "title": info.get("title") or "",
        "duration": info.get("duration") or 0,
        "heights": sorted(heights, reverse=True),
        "fps": sorted(rates),
        "vcodecs": sorted(codecs),
        "mp4Heights": sorted(mp4_heights, reverse=True),
    }


def download(message, job=None):

    url = wanted_url(message.get("url", ""))
    if not url:
        return {"type": "error", "reason": "bad-url",
                "detail": "Only http and https addresses can be downloaded."}

    folder, problem = wanted_folder(message.get("directory") or downloads_folder())
    if problem:
        return {"type": "error", "reason": "bad-folder", "detail": problem}

    paths = message.get("tools")
    ytdlp, _ = locate("yt-dlp", paths)
    if not ytdlp:
        return {"type": "error", "reason": "no-ytdlp",
                "detail": "yt-dlp is not installed, or not on the PATH."}

    choice = message.get("format")
    if isinstance(choice, dict) and choice.get("container") == "gif":
        return download_gif(message, choice, url, folder, ytdlp, job)

    try:
        chosen = format_args(choice)
        container = one_of((choice if isinstance(choice, dict) else {}).get("container"),
                           CONTAINERS, "container") or "mp4"
        cut = range_args(message.get("range"))
    except ValueError as error:
        return {"type": "error", "reason": "bad-format", "detail": str(error)}

    if cut and "--sponsorblock-remove" in chosen:
        return {"type": "error", "reason": "bad-format",
                "detail": "SponsorBlock removal cannot be combined with a time range."}

    # A name the user typed, or yt-dlp's own template. The extension stays
    # yt-dlp's: it decides the real container, and a webm merge can land as
    # mkv. The free name is taken against the container that was asked for,
    # which is the one it lands in nearly every time; --no-overwrites below
    # catches the times it does not.
    template = "%(title).150B [%(id)s].%(ext)s"
    if message.get("name"):
        # A per cent sign means a field to yt-dlp, so a name holding one would
        # be read as part of the template rather than as itself. It goes.
        wanted = str(message["name"]).replace("%", "")
        stem = safe_stem(wanted, "video")
        if not cut:
            stem = free_name(folder, stem, container).stem
        template = f"{stem}.%(ext)s"

    ffmpeg, _ = locate("ffmpeg", paths)
    if cut and not ffmpeg:
        return {"type": "error", "reason": "no-ffmpeg", "detail": "Trimming needs FFmpeg."}

    if cut:
        job = job if job is not None else DownloadJob()
        with tempfile.TemporaryDirectory(prefix=".cta-trim-", dir=folder) as temporary:
            stage = Path(temporary)
            command = download_command(ytdlp, ffmpeg, stage, template)
            code, file, detail = run_download(command + chosen + cut + ["--", url], job)
            with job.lock:
                if job.cancelled:
                    return {"type": "error", "reason": "cancelled"}
                if code == 0 and staged_file(file, stage):
                    if "--keep-video" in chosen:
                        for retained in sorted(stage.iterdir()):
                            if (retained != file and retained.stem == file.stem
                                    and staged_file(retained, stage)):
                                publish_download(folder, retained.stem, retained)
                    return publish_download(folder, file.stem, file)
            return {"type": "error", "reason": "ytdlp-failed", "code": code,
                    "detail": detail or "No trimmed file was downloaded."}

    command = download_command(ytdlp, ffmpeg, folder, template)
    code, file, detail = run_download(command + chosen + cut + ["--", url])
    if code == 0 and file and file.is_file():
        return download_result(file)
    return {"type": "error", "reason": "ytdlp-failed", "code": code, "detail": detail}


def download_command(ytdlp, ffmpeg, folder, template):
    # The address is appended after --. No shell is involved.
    command = [
        ytdlp,
        "--no-config",
        "--newline",
        "--no-colors",
        "--no-playlist",
        # Nothing already in the folder is ever written over, named or not.
        "--no-overwrites",
        # --print implies --quiet, which would silence progress entirely.
        "--no-quiet",
        "--paths", str(folder),
        "--output", template,
        "--progress-template",
        "download:" + PROGRESS_MARK
        + "%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
        "--print", "after_move:" + FILE_MARK + "%(filepath)s",
    ]

    # yt-dlp does its own PATH search, so an ffmpeg that was set in Settings
    # or found in Downloads is invisible to it unless it is told. Handing over
    # the one this helper resolved also removes any chance of the two of them
    # picking different copies.
    if ffmpeg:
        command += ["--ffmpeg-location", ffmpeg]

    return command + runtime_args(ytdlp)


def run_download(command, job=None, phase=None):
    tail = deque(maxlen=TAIL_LINES)
    produced = None

    def line_read(line):
        nonlocal produced
        if line.startswith(PROGRESS_MARK):
            parts = (line[len(PROGRESS_MARK):].split("|") + ["", "", ""])[:3]
            progress = {"type": "progress", "percent": parts[0].strip(),
                        "speed": parts[1].strip(), "eta": parts[2].strip()}
            if phase is not None:
                progress["phase"] = phase
            write_message(progress)
        elif line.startswith(FILE_MARK):
            produced = Path(line[len(FILE_MARK):].strip())
        elif line.strip():
            tail.append(line)

    try:
        code = capture_lines(command, line_read, job)
    except OSError as error:
        return None, None, str(error)
    return code, produced, "\n".join(tail)


def download_result(file):
    return {
        "type": "done", "file": str(file), "name": file.name,
        "bytes": file.stat().st_size,
    }


def staged_file(file, stage):
    return file and file.resolve().parent == stage.resolve() and file.is_file() and file.stat().st_size


def wanted_seconds(value, limit, name):
    """A number of seconds, or None. Nothing from outside becomes an option."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} cannot be {value!r}")
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} cannot be {value!r}")
    if not math.isfinite(seconds) or seconds < 0 or seconds > limit:
        raise ValueError(f"{name} cannot be {value!r}")
    return round(seconds, 3)


def range_args(cut):
    if cut is None:
        return []
    if not isinstance(cut, dict):
        raise ValueError("A video range must be an object.")
    start = wanted_seconds(cut.get("start"), math.inf, "From") or 0
    end = wanted_seconds(cut.get("end"), math.inf, "To")
    if end is not None and end <= start:
        raise ValueError("To must be after From.")
    precise = cut.get("precise", False)
    if not isinstance(precise, bool):
        raise ValueError("Precise cut must be true or false.")
    # Fixed decimal notation keeps very short values out of exponent notation.
    end_time = f"{end:.3f}" if end is not None else "inf"
    args = ["--download-sections", f"*{start:.3f}-{end_time}"]
    if precise:
        args.append("--force-keyframes-at-cuts")
    return args


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class JobLimits(ctypes.Structure):
        _fields_ = [
            ("per_process_time", ctypes.c_int64), ("per_job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t), ("active_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        ]

    class ExtendedJobLimits(ctypes.Structure):
        _fields_ = [("basic", JobLimits), ("io_counters", ctypes.c_uint64 * 6),
                    ("memory_limits", ctypes.c_size_t * 4)]

    class JobAccounting(ctypes.Structure):
        _fields_ = [("time_totals", ctypes.c_int64 * 4), ("page_faults", wintypes.DWORD),
                    ("total_processes", wintypes.DWORD), ("active_processes", wintypes.DWORD),
                    ("terminated_processes", wintypes.DWORD)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    class WindowsJob:
        BASIC_ACCOUNTING = 1
        EXTENDED_LIMITS = 9
        KILL_ON_CLOSE = 0x2000

        def __init__(self):
            self.handle = kernel32.CreateJobObjectW(None, None)
            if not self.handle:
                raise ctypes.WinError(ctypes.get_last_error())
            limits = ExtendedJobLimits()
            limits.basic.flags = self.KILL_ON_CLOSE
            if not kernel32.SetInformationJobObject(
                self.handle, self.EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits),
            ):
                error = ctypes.WinError(ctypes.get_last_error())
                self.close()
                raise error

        def start(self, command, options):
            # The launcher waits on stdin until it is inside the Job Object.
            # yt-dlp and FFmpeg automatically inherit membership from it.
            launcher = [sys.executable]
            if not getattr(sys, "frozen", False):
                launcher = [getattr(sys, "_base_executable", sys.executable),
                            str(Path(__file__).resolve())]
            process = subprocess.Popen(
                [*launcher, "--run-job-child", *command], stdin=subprocess.PIPE, **options)
            assigned = False
            try:
                if not kernel32.AssignProcessToJobObject(self.handle, int(process._handle)):
                    raise ctypes.WinError(ctypes.get_last_error())
                assigned = True
                process.stdin.write("1")
                process.stdin.close()
            except BaseException:
                with process:
                    if assigned:
                        self.stop()
                    else:
                        process.kill()
                raise
            process.cta_windows_job = self
            return process

        def stop(self):
            if not kernel32.TerminateJobObject(self.handle, 1):
                raise ctypes.WinError(ctypes.get_last_error())
            self.wait()

        def wait(self):
            accounting = JobAccounting()
            while True:
                if not kernel32.QueryInformationJobObject(
                    self.handle, self.BASIC_ACCOUNTING, ctypes.byref(accounting),
                    ctypes.sizeof(accounting), None,
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                if accounting.active_processes == 0:
                    return
                time.sleep(0.01)

        def close(self):
            kernel32.CloseHandle(self.handle)


class DownloadJob:
    """One cancellable clip download on a dedicated native port."""

    def __init__(self):
        self.cancelled = False
        self.process = None
        self.lock = threading.Lock()

    def listen(self):
        try:
            message = read_message()
        except (ValueError, OSError):
            return
        if message is None or (isinstance(message, dict) and message.get("type") == "cancel"):
            with self.lock:
                self.cancelled = True
                stop_process(self.process)

    def start(self, command, options):
        with self.lock:
            if self.cancelled:
                return None
            if os.name == "nt":
                windows_job = WindowsJob()
                try:
                    self.process = windows_job.start(command, options)
                except BaseException:
                    windows_job.close()
                    raise
            else:
                self.process = subprocess.Popen(command, start_new_session=True, **options)
                self.process.cta_process_group = True
            return self.process

    def finish(self, process):
        windows_job = getattr(process, "cta_windows_job", None)
        try:
            if windows_job:
                windows_job.wait()
        finally:
            with self.lock:
                self.process = None
                if windows_job:
                    windows_job.close()


def capture_lines(command, on_line, job=None):
    global child
    options = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                   text=True, errors="replace", bufsize=1, shell=False)
    process = job.start(command, options) if job is not None else subprocess.Popen(command, **options)
    if process is None:
        return None
    child = process
    try:
        with process:
            try:
                for line in process.stdout:
                    on_line(line.rstrip("\n"))
            except BaseException:
                stop_process(process)
                raise
        return process.returncode
    except BrokenPipeError:
        sys.exit(0)
    finally:
        try:
            if job is not None:
                job.finish(process)
        finally:
            child = None


def gif_commands(ffmpeg, source, output, start, length, rate, width,
                 colors=256, dither="bayer", repeat="forever"):
    # Limit both reads to the same interval. A split filter would buffer every
    # scaled frame while waiting for palettegen to finish reading the input.
    clip = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-progress", "pipe:1"]
    if start:
        clip += ["-ss", str(start)]
    if length:
        clip += ["-t", str(length)]
    clip += ["-i", str(source)]
    scale = f"fps={rate},scale={width}:-2:flags=lanczos"
    palette = output.with_name("palette.png")
    generate = [*clip, "-filter_threads", "1",
                "-map", "0:v:0", "-vf", f"{scale},palettegen=max_colors={colors}:stats_mode=full",
                "-frames:v", "1", "-update", "1", str(palette)]
    encode = [*clip, "-i", str(palette), "-filter_complex_threads", "1", "-an",
              "-filter_complex", f"[0:v:0]{scale}[scaled];"
              f"[scaled][1:v:0]paletteuse=dither={GIF_DITHER[dither]}:diff_mode=rectangle[gif]",
              "-map", "[gif]", "-loop", str(GIF_REPEAT[repeat]), str(output)]
    return generate, encode


def encode_gif(commands, job=None):
    tail = deque(maxlen=TAIL_LINES)
    seconds = 0

    def line_read(line):
        nonlocal seconds
        key, separator, value = line.partition("=")
        if key == "out_time_us" and value.isdigit():
            seconds = round(int(value) / 1000000, 2)
            write_message({"type": "progress", "phase": "encode",
                           "seconds": seconds})
        elif line and not separator:
            tail.append(line)

    for command in commands:
        result = Path(command[-1])
        try:
            code = capture_lines(command, line_read, job)
        except OSError as error:
            return 0, {"type": "error", "reason": "ffmpeg-failed", "detail": str(error)}
        if code != 0 or not result.is_file() or not result.stat().st_size:
            return 0, {"type": "error", "reason": "ffmpeg-failed", "code": code,
                       "detail": "\n".join(tail) or "FFmpeg produced no GIF frames."}
    return seconds, None


def move_without_replacing(source, output):
    """Use native no-replace rename on filesystems without hard links."""
    if os.name == "nt":
        source.rename(output)
        return

    try:
        os.link(source, output)
        return
    except OSError as error:
        if error.errno not in (
            errno.EPERM, errno.EACCES, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS,
        ):
            raise
        link_error = error

    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    old_path, new_path = os.fsencode(source), os.fsencode(output)
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        at_fdcwd = -100
        rename_noreplace = 1
        libc.renameat2.argtypes = [
            ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        status = libc.renameat2(at_fdcwd, old_path, at_fdcwd, new_path, rename_noreplace)
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename_excl = 0x00000004
        libc.renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        status = libc.renamex_np(old_path, new_path, rename_excl)
    else:
        raise link_error
    if status != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(source), None, str(output))


def publish_download(folder, name, source):
    # The staging folder is on the destination filesystem. Publish the
    # completed file atomically, without reserving an empty destination.
    stem = safe_stem(name, "video")
    for count in itertools.count():
        suffix = f" ({count})" if count else ""
        output = folder / f"{stem}{suffix}{source.suffix}"
        try:
            move_without_replacing(source, output)
        except FileExistsError:
            continue
        return download_result(output)


def download_gif(message, choice, url, folder, ytdlp, job):
    ffmpeg, _ = locate("ffmpeg", message.get("tools"))
    if not ffmpeg:
        return {"type": "error", "reason": "no-ffmpeg", "detail": "GIF encoding needs FFmpeg."}
    try:
        start = wanted_seconds(choice.get("start"), MAX_START, "From") or 0
        length = wanted_seconds(choice.get("length"), MAX_LENGTH, "Length")
        if length is None:
            length = 3
        if length < 0.01:
            raise ValueError("GIF length must be at least 0.01 seconds.")
        rate = one_of(choice.get("fps"), GIF_FPS, "fps") or 12
        width = one_of(choice.get("width"), GIF_WIDTHS, "width") or 320
        colors = one_of(choice.get("colors"), GIF_COLORS, "colors") or 256
        dither = one_of(choice.get("dither"), GIF_DITHER, "dithering") or "bayer"
        repeat = one_of(choice.get("repeat"), GIF_REPEAT, "loop") or "forever"
    except ValueError as error:
        return {"type": "error", "reason": "bad-format", "detail": str(error)}

    job = job if job is not None else DownloadJob()
    cancelled = {"type": "error", "reason": "cancelled"}
    with tempfile.TemporaryDirectory(prefix=".cta-gif-", dir=folder) as temporary:
        stage = Path(temporary)
        inputs = stage / "source"
        inputs.mkdir()
        template = "%(title).150B [%(id)s].%(ext)s"
        command = download_command(ytdlp, ffmpeg, inputs, template)
        write_message({"type": "progress", "phase": "download"})
        code, source, detail = run_download(command + ["-f", "bv/b", "--", url], job,
                                            phase="download")
        if job.cancelled:
            return cancelled
        if code != 0 or not staged_file(source, inputs):
            return {"type": "error", "reason": "ytdlp-failed", "code": code,
                    "detail": detail or "No video source was downloaded for the GIF."}

        encoded = stage / "encoded.gif"
        write_message({"type": "progress", "phase": "encode", "seconds": 0})
        commands = gif_commands(ffmpeg, source, encoded, start, length,
                                rate, width, colors, dither, repeat)
        _, problem = encode_gif(commands, job)
        with job.lock:
            if job.cancelled:
                return cancelled
            if problem:
                return problem
            return publish_download(folder, message.get("name") or source.stem, encoded)


def safe_stem(stem, fallback):
    """A file name with nothing in it that means something to a filesystem."""
    safe = "".join(ch for ch in str(stem) if ch not in '/\\:*?"<>|').strip()
    return (safe or fallback)[:120]


def free_name(folder, stem, ext):
    """A name nothing is using, so a conversion never overwrites a file."""
    safe = safe_stem(stem, "converted")
    at = folder / f"{safe}.{ext}"
    count = 1
    while at.exists():
        at = folder / f"{safe} ({count}).{ext}"
        count += 1
    return at


def wanted_input(path):
    """The file to read, which has to be a real file inside the home folder.

    The add-on writes what the user picked into the download folder first,
    because a file chosen in a browser has no path the add-on can see. So this
    is handed an absolute path, and checks it the same way a folder is checked:
    resolved first, so no link leads out of the home folder.
    """
    if not path:
        return None, "No file was named."
    home = Path.home().resolve()
    try:
        file = Path(path).expanduser().resolve()
    except (OSError, RuntimeError) as error:
        return None, str(error)
    if home not in file.parents:
        return None, f"{file} is outside your home folder."
    if not file.is_file():
        return None, f"{file} is not there."
    return file, None


def convert(message):
    """One file into another, with ffmpeg, on the user's own computer.

    The reply is small on purpose: the add-on hears where the file landed and
    reads it from there. A native message back to the browser is capped at
    1 MB, so handing back the bytes was never an option.
    """
    source, input_problem = wanted_input(message.get("input"))
    # Only the browser's staging directory contains disposable copies. Never
    # unlink a resolved symlink target or a file replaced during conversion.
    staged = (message.get("temporary") is True and source is not None
              and source.parent.parts[-2:] == ("convert-them-all", "tmp")
              and Path(message["input"]).absolute() == source)
    identity = source.stat() if staged else None
    try:
        return convert_file(message, source, input_problem)
    finally:
        if identity is not None:
            try:
                if os.path.samestat(identity, source.lstat()):
                    source.unlink()
            except OSError:
                pass


def convert_file(message, source, input_problem):
    try:
        target = one_of(message.get("target"), CONVERSIONS.keys(), "target")
    except ValueError as error:
        return {"type": "error", "reason": "bad-target", "detail": str(error)}
    if not target:
        return {"type": "error", "reason": "bad-target",
                "detail": "No target was named."}
    plan = CONVERSIONS[target]

    folder, problem = wanted_folder(message.get("directory") or downloads_folder())
    if problem:
        return {"type": "error", "reason": "bad-folder", "detail": problem}

    if input_problem:
        return {"type": "error", "reason": "bad-input", "detail": input_problem}

    paths = message.get("tools")
    ffmpeg, _ = locate("ffmpeg", paths)
    if not ffmpeg:
        return {"type": "error", "reason": "no-ffmpeg",
                "detail": "ffmpeg is not installed, or not on the PATH."}

    try:
        bitrate = one_of(message.get("bitrate"), AUDIO_BITRATES, "bitrate")
    except ValueError as error:
        return {"type": "error", "reason": "bad-format", "detail": str(error)}

    try:
        start = wanted_seconds(message.get("start"), MAX_START, "start")
        length = wanted_seconds(message.get("length"), MAX_LENGTH, "length")
        fps = one_of(message.get("fps"), GIF_FPS, "fps")
        width = one_of(message.get("width"), GIF_WIDTHS, "width")
    except ValueError as error:
        return {"type": "error", "reason": "bad-format", "detail": str(error)}

    name = message.get("name") or source.stem
    if plan.get("gif"):
        with tempfile.TemporaryDirectory(prefix=".cta-gif-", dir=folder) as work:
            out = Path(work) / "encoded.gif"
            commands = gif_commands(ffmpeg, source, out, start, length, fps or 12, width or 320)
            seconds, problem = encode_gif(commands)
            if problem:
                return problem
            return {**publish_download(folder, name, out), "type": "converted", "seconds": seconds}

    command = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
               "-progress", "pipe:1"]
    # Before -i, so the seek is done by skipping rather than by decoding
    # everything up to that point and throwing it away.
    if plan.get("range") and start:
        command += ["-ss", str(start)]
    command += ["-i", str(source)]
    if plan.get("range") and length:
        command += ["-t", str(length)]
    command += list(plan["args"])
    if plan.get("bitrate") and bitrate:
        command += ["-b:a", f"{bitrate}k"]
    # A successful exit can still leave a header-only file. Publish only
    # after checking the final progress report, in the destination filesystem.
    with tempfile.TemporaryDirectory(prefix=".cta-convert-", dir=folder) as work:
        out = Path(work) / ("encoded." + plan["ext"])
        return encode_local(command + [str(out)], out, folder, name, plan.get("range"))


def encode_local(command, out, folder, name, require_video):
    global child

    try:
        child = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, shell=False,
        )
    except OSError as error:
        child = None
        return {"type": "error", "reason": "ffmpeg-failed", "detail": str(error)}

    # ffmpeg's -progress output is key=value lines, one block per update, with
    # out_time_us saying how far into the file it has read.
    tail = deque(maxlen=TAIL_LINES)
    seconds = 0
    frames = 0
    try:
        for line in child.stdout:
            line = line.strip()
            if line.startswith("frame="):
                count = line.partition("=")[2].strip()
                if count.isdigit():
                    frames = int(count)
            elif line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                value = line.split("=", 1)[1]
                if value.isdigit():
                    # out_time_us is microseconds; the older out_time_ms is too,
                    # despite its name.
                    seconds = int(value) / 1000000
                    write_message({"type": "progress", "seconds": round(seconds, 1)})
            elif "=" not in line and line:
                tail.append(line)
    except BrokenPipeError:
        stop_child()

    code = child.wait()
    child = None

    if code == 0 and require_video and not frames:
        return {"type": "error", "reason": "ffmpeg-failed",
                "detail": "No video frames in the selected range. Check the start and length."}
    if code == 0 and out.is_file() and out.stat().st_size:
        return {**publish_download(folder, name, out), "type": "converted",
                "seconds": round(seconds, 1)}
    return {
        "type": "error",
        "reason": "ffmpeg-failed",
        "code": code,
        "detail": "\n".join(tail) or f"ffmpeg stopped with code {code}.",
    }


def handle(message):
    kind = message.get("type") if isinstance(message, dict) else None
    if kind == "ping":
        return report(message.get("tools"))
    if kind == "check-folder":
        return {"type": "folder", **folder_state(message.get("path", ""))}
    if kind == "download":
        return download(message)
    if kind == "probe":
        return probe(message)
    if kind == "convert":
        return convert(message)
    return {
        "type": "error",
        "reason": "unknown-request",
        "detail": f"This plugin does not understand {kind!r}.",
        "version": VERSION,
        "host": LEGACY_VERSION,
    }


def main():
    if os.name == "nt":
        import msvcrt
        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
    signal.signal(signal.SIGTERM, stop_child)
    while True:
        try:
            message = read_message()
        except (ValueError, struct.error) as error:
            write_message({"type": "error", "reason": "bad-message", "detail": str(error)})
            return
        if message is None:
            return
        choice = message.get("format") if isinstance(message, dict) else None
        gif = isinstance(choice, dict) and choice.get("container") == "gif"
        if isinstance(message, dict) and message.get("type") == "download" and (
            gif or message.get("range") is not None
        ):
            job = DownloadJob()
            threading.Thread(target=job.listen, daemon=True).start()
            try:
                write_message(download(message, job))
            except BrokenPipeError:
                return
            except Exception as error:
                write_message({"type": "error", "reason": "helper-failed", "detail": str(error)})
            return
        try:
            write_message(handle(message))
        except Exception as error:  # noqa: BLE001 - the add-on must hear about it
            write_message({"type": "error", "reason": "helper-failed", "detail": str(error)})


if __name__ == "__main__":
    if os.name == "nt" and sys.argv[1:2] == ["--run-job-child"]:
        if sys.stdin.buffer.read(1) != b"1":
            sys.exit(1)
        sys.exit(subprocess.call(sys.argv[2:], stdin=subprocess.DEVNULL,
                                 stdout=sys.stdout, stderr=sys.stderr, shell=False))
    main()
