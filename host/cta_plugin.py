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

import json
import os
import time
import urllib.request
import platform
import shutil
import signal
import struct
import subprocess
import sys
import urllib.parse
from collections import deque
from pathlib import Path

# The plugin's own version, semantic and its own: it ships on its own tag and
# moves at its own pace, so it is not the add-on's number. Raise the middle
# number when the add-on can ask for something new, and say so in "can" below
# as well, because that is what the add-on actually reads.
VERSION = "1.0.1"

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
    "gif": {"ext": "gif", "args": ["-an"], "range": True, "gif": True},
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


def read_message():
    raw = sys.stdin.buffer.read(4)
    if len(raw) < 4:
        return None
    (length,) = struct.unpack("@I", raw)
    body = sys.stdin.buffer.read(length)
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


# yt-dlp needs a JavaScript runtime to unscramble some sites, YouTube above all.
# Only deno is enabled by default, so a runtime that is already here is named on
# the command line rather than asking anyone to install another one.
JS_RUNTIMES = ("deno", "bun", "node")

# Which releases exist, asked once a day. yt-dlp ships every few weeks, so
# counting days since a release says nothing useful: being on the newest one
# must look the same whether it came out yesterday or last month.
RELEASES_URL = "https://api.github.com/repos/yt-dlp/yt-dlp/releases?per_page=8"
RELEASES_TTL = 24 * 60 * 60
RELEASES_TIMEOUT = 5


def js_runtime():
    for name in JS_RUNTIMES:
        found = shutil.which(name)
        if found:
            return {"found": True, "name": name, "path": found}
    return {"found": False}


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
        "can": {"convert": True, "name": True},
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
    if child and child.poll() is None:
        child.terminate()
    sys.exit(0)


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
            [ytdlp, "--no-config", "--no-warnings", "--no-playlist", "-J", "--", url],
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


def download(message):
    global child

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

    try:
        chosen = format_args(message.get("format"))
        container = one_of((message.get("format") or {}).get("container"),
                           CONTAINERS, "container") or "mp4"
    except ValueError as error:
        return {"type": "error", "reason": "bad-format", "detail": str(error)}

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
        stem = free_name(folder, safe_stem(wanted, "video"), container).stem
        template = f"{stem}.%(ext)s"

    # The address goes after --, so one that starts with a dash cannot be read
    # as an option. No shell is involved at any point.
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
    ffmpeg, _ = locate("ffmpeg", paths)
    if ffmpeg:
        command += ["--ffmpeg-location", ffmpeg]

    runtime = js_runtime()
    if runtime["found"] and runtime["name"] != "deno":
        command += ["--js-runtimes", runtime["name"]]

    command += chosen + ["--", url]

    try:
        child = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, shell=False,
        )
    except OSError as error:
        child = None
        return {"type": "error", "reason": "ytdlp-failed", "detail": str(error)}

    tail = deque(maxlen=TAIL_LINES)
    produced = None
    try:
        for line in child.stdout:
            line = line.rstrip("\n")
            if line.startswith(PROGRESS_MARK):
                parts = (line[len(PROGRESS_MARK):].split("|") + ["", "", ""])[:3]
                write_message({
                    "type": "progress",
                    "percent": parts[0].strip(),
                    "speed": parts[1].strip(),
                    "eta": parts[2].strip(),
                })
            elif line.startswith(FILE_MARK):
                produced = line[len(FILE_MARK):].strip()
            elif line.strip():
                tail.append(line)
    except BrokenPipeError:
        # The add-on went away mid-download.
        stop_child()

    code = child.wait()
    child = None

    if code == 0 and produced:
        file = Path(produced)
        return {
            "type": "done",
            "file": str(file),
            "name": file.name,
            "bytes": file.stat().st_size if file.is_file() else 0,
        }
    return {
        "type": "error",
        "reason": "ytdlp-failed",
        "code": code,
        "detail": "\n".join(tail),
    }


def wanted_seconds(value, limit, name):
    """A number of seconds, or None. Nothing from outside becomes an option."""
    if value is None or value == "":
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} cannot be {value!r}")
    if seconds < 0 or seconds > limit:
        raise ValueError(f"{name} cannot be {value!r}")
    return round(seconds, 3)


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


def wanted_input(path, folder):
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
    global child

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

    source, problem = wanted_input(message.get("input"), folder)
    if problem:
        return {"type": "error", "reason": "bad-input", "detail": problem}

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

    out = free_name(folder, message.get("name") or source.stem, plan["ext"])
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
    if plan.get("gif"):
        # One pass over the clip to collect a palette and another to use it.
        # split and palettegen in one filter chain is how ffmpeg does it
        # without writing a palette file in between.
        rate = fps or 12
        size = width or 320
        command += ["-filter_complex",
                    f"fps={rate},scale={size}:-2:flags=lanczos,split[a][b];"
                    "[a]palettegen=stats_mode=diff[p];"
                    "[b][p]paletteuse=dither=bayer:bayer_scale=5"
                    ":diff_mode=rectangle"]
    command += [str(out)]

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
    try:
        for line in child.stdout:
            line = line.strip()
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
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

    # The temp file goes whatever happened, and only when the add-on says it
    # made one: a path this helper was merely pointed at is not its to delete.
    if message.get("temporary"):
        try:
            source.unlink(missing_ok=True)
        except OSError:
            pass

    if code == 0 and out.is_file() and out.stat().st_size:
        return {
            "type": "converted",
            "file": str(out),
            "name": out.name,
            "bytes": out.stat().st_size,
            "seconds": round(seconds, 1),
        }
    # A part-written file is worse than none: it looks like a result.
    try:
        if out.is_file() and not out.stat().st_size:
            out.unlink(missing_ok=True)
    except OSError:
        pass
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
    signal.signal(signal.SIGTERM, stop_child)
    while True:
        try:
            message = read_message()
        except (ValueError, struct.error) as error:
            write_message({"type": "error", "reason": "bad-message", "detail": str(error)})
            return
        if message is None:
            return
        try:
            write_message(handle(message))
        except Exception as error:  # noqa: BLE001 - the add-on must hear about it
            write_message({"type": "error", "reason": "helper-failed", "detail": str(error)})


if __name__ == "__main__":
    main()
