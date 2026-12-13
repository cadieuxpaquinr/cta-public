# Convert Them All Firefox plugin

The plugin lets the Convert Them All Firefox add-on run yt-dlp and FFmpeg
on your computer for video downloads and media conversion.

[Download 1.1.0](https://github.com/cadieuxpaquinr/cta-public/releases/tag/plugin-v1.1.0) · [Install on Linux, Windows or macOS](SCRIPT_INSTALL.md)

## What’s new in 1.1.0

- **Trim video downloads.** Set **From** and **To** to save a clip. Turn on frame-accurate cutting for precise edits.
- **Make animated GIFs.** Choose a start time and length, then adjust the frame rate, width, palette, dithering and looping.
- **Use less memory for local GIFs.** The plugin reads only the selected part of the video.
- **Protect your original files.** The plugin checks for empty video output and limits cleanup to temporary copies.

The new controls require Convert Them All 0.6.0 or later. Video downloads use
yt-dlp. Trimming and GIF encoding also require FFmpeg.

## Independent AI code review

[✓ CodeRabbit review completed for PR #1](https://github.com/cadieuxpaquinr/cta-public/runs/150993037032)

All nine review threads were resolved. [CodeRabbit’s final review](https://github.com/cadieuxpaquinr/cta-public/pull/1#issuecomment-7666480432)
reported no new actionable findings at commit `c969c45`. CodeRabbit withheld
automatic approval because the pull request changed its approval settings.

The release includes [later changes to GIF encoding and file handling](https://github.com/cadieuxpaquinr/cta-public/compare/c969c45...plugin-v1.1.0)
outside that review. The [1.1.0 installer checks](https://github.com/cadieuxpaquinr/cta-public/actions/runs/49132083550)
passed on Linux, Windows and macOS.
