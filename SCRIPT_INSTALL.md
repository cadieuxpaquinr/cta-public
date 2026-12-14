# Install the Convert Them All plugin

The plugin connects the Firefox add-on to yt-dlp and ffmpeg on your
computer. Install it for video downloads, MP3 or M4A conversion, and the
Media editor. The add-on detects it when you reload the setup page.

## Choose an installer

The compiled downloads include the plugin and installer. They support Linux
x64, Windows x64, and Apple silicon Macs. For Intel Macs, other architectures,
or to read the plugin before running it, use the Python download.

Find your system: **[Linux](#linux)** · **[Windows](#windows)** ·
**[macOS](#macos)**

---

## Linux

### A. Compiled installer

**1. Download the plugin.**

<https://github.com/cadieuxpaquinr/cta-public/releases/latest/download/cta-plugin-linux.zip>

**2. Unzip it.** In your file manager, right-click the file and choose
"Extract Here". You now have a folder called `cta-plugin-linux`.

**3. Open a terminal in that folder.** In most file managers, right-click
inside the folder and choose "Open in Terminal". If yours has no such entry,
open a terminal and type `cd `, then drag the folder onto the window, then
press Enter.

**4. Run the installer.**

```sh
sh ./install.sh
```

**5. Go back to Convert Them All and press "installation complete, reload".**

### B. Python installer

**1. Check that Python is installed.**

```sh
python3 --version
```

If that prints an error, install it with your package manager, for example
`sudo apt install python3`.

**2. Download the code.**

<https://github.com/cadieuxpaquinr/cta-public/releases/latest/download/cta-plugin-source.zip>

**3. Unzip it,** the same way as above.

**4. Open a terminal in `cta-plugin-source/host`.**

**5. Run the installer.**

```sh
sh ./install.sh
```

**6. Go back to Convert Them All and press "installation complete, reload".**

### If it does not work

**A Firefox installed as a snap reads its own folder.** `install.sh` writes
the plugin's manifest to both the ordinary folder and
`~/snap/firefox/common/.mozilla/native-messaging-hosts/`, so a snap Firefox
finds it. It says so when it does.

Snap runs the plugin confined, so yt-dlp and ffmpeg outside that confinement
may not be reachable from it. If a download fails saying nothing was found
while those programs are plainly installed, that is the likely reason, and the
Firefox from your distribution or from mozilla.org does not have it. To find
out which you have:

```sh
which firefox
```

A path under `/snap/` means you have the snap.

---

## Windows

### A. Compiled installer

**1. Download the plugin.**

<https://github.com/cadieuxpaquinr/cta-public/releases/latest/download/cta-plugin-windows.zip>

**2. Unzip it.** Right-click the downloaded file and choose "Extract All",
then "Extract". You now have a folder called `cta-plugin-windows`.

**3. Open that folder.**

**4. Double-click `cta-install.exe`.** A black window appears, says what it
did, and waits for you to press a key. No terminal, no typing.

**5. Go back to Convert Them All and press "installation complete, reload".**

### B. Python installer

**1. Install Python.**

<https://www.python.org/downloads/>

On the first screen of the installer, **tick "Add python.exe to PATH"** before
pressing Install. Without that tick nothing below will find it.

**2. Download the code.**

<https://github.com/cadieuxpaquinr/cta-public/releases/latest/download/cta-plugin-source.zip>

**3. Unzip it,** the same way as above.

**4. Open `cta-plugin-source/host`.**

**5. Open PowerShell there.** Hold Shift, right-click on an empty part of the
folder, and choose "Open PowerShell window here". On Windows 11 choose "Open
in Terminal".

**6. Run the installer.**

```powershell
python install.py
```

**7. Go back to Convert Them All and press "installation complete, reload".**

### If Windows warns you

**"Windows protected your PC", or a warning about an unknown publisher.**
Neither program is signed, because a signing certificate costs money every
year. Press "More info", then "Run anyway". It can appear twice: once for the
installer, and once later when Firefox first starts the plugin. If you would
rather not, use route B: `install.py` and `cta_plugin.py` are both text, and you
can read every line of them first.

**The window closed before you could read it.** It waits for a key, so that
should not happen. If it does, the installer did not start at all, which
usually means the folder was not unzipped: running it from inside the zip
preview will not work.

---

## macOS

### A. Compiled installer

**1. Download the plugin.**

<https://github.com/cadieuxpaquinr/cta-public/releases/latest/download/cta-plugin-macos.zip>

**2. Unzip it.** Double-click the downloaded file. You now have a folder
called `cta-plugin-macos`.

**3. Open `cta-plugin` once.** If macOS blocks it and you trust the download,
open **System Settings → Privacy & Security** and choose **Open Anyway** for
`cta-plugin`. You can also use the Python installer below.
[Apple’s instructions for opening an unnotarized app](https://support.apple.com/en-us/102445)

**4. Open a terminal in that folder.** Right-click the folder, then
"Services", then "New Terminal at Folder". If that entry is missing, open
Terminal, type `cd `, drag the folder onto the window, and press Enter.

**5. Run the installer.**

```sh
sh ./install.sh
```

**6. Go back to Convert Them All and press "installation complete, reload".**

### B. Python installer

**1. Check that Python is installed.**

```sh
python3 --version
```

If macOS offers to install the developer tools, accept; that is where Python
comes from. Otherwise get it from <https://www.python.org/downloads/>.

**2. Download the code.**

<https://github.com/cadieuxpaquinr/cta-public/releases/latest/download/cta-plugin-source.zip>

**3. Unzip it,** by double-clicking.

**4. Open a terminal in `cta-plugin-source/host`.**

**5. Run the installer.**

```sh
sh ./install.sh
```

**6. Go back to Convert Them All and press "installation complete, reload".**

---

## What the installer does

It writes one small file telling Firefox where the plugin is, and nothing
else. No service, no startup entry, nothing outside your own user account:

- **Linux**: `~/.mozilla/native-messaging-hosts/cta_plugin.json`
- **macOS**:
  `~/Library/Application Support/Mozilla/NativeMessagingHosts/cta_plugin.json`
- **Windows**: the same file beside the plugin, named once in the registry
  under `HKEY_CURRENT_USER\Software\Mozilla\NativeMessagingHosts`

**Leave the folder where it is.** The file points at it. If you move the
plugin later, run the installer again from its new home.

## Uninstalling

Delete that file, and delete the folder you unzipped.

```sh
rm ~/.mozilla/native-messaging-hosts/cta_plugin.json
```

On Windows, delete the registry key of the same name with `regedit`, or run:

```powershell
Remove-Item 'HKCU:\Software\Mozilla\NativeMessagingHosts\cta_plugin'
```

## After it is installed

| External dependency | Features that use it |
| --- | --- |
| CTA companion | Video downloads, MP3/M4A conversion, and the Media editor |
| [yt-dlp](https://github.com/yt-dlp/yt-dlp#installation) | Video downloads |
| [FFmpeg](https://ffmpeg.org/download.html) | Merging separate video and audio tracks, video trims and GIFs, MP3/M4A conversion, and the Media editor |
| [Node.js](https://nodejs.org/en/download) | YouTube downloads |
| Python 3 | The companion’s Python installer and source version |

For YouTube downloads, install Node.js on your PATH. On Windows, use
companion 1.1.1 or later to detect Node.js from the saved Windows PATH. Some yt-dlp packages require a separate installation of the
YouTube components. [yt-dlp’s package instructions](https://github.com/yt-dlp/yt-dlp/wiki/EJS#step-2-install-ejs-challenge-solver-scripts-yt-dlp-ejs)

Open **Video downloads** on the add-on’s home page and choose **Check again**
to see which tools the companion finds.

**You can leave yt-dlp and FFmpeg in Downloads.** Both are looked for there, including
inside the folder an unzipped ffmpeg build makes, and inside the second folder
of the same name that Windows adds when you use "Extract All". There is
nothing to move and no PATH to edit. If you keep them somewhere else, say
where in Settings, under Programs.
