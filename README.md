# gd-dl

A zero-dependency Python CLI utility for downloading **VBR MP3** tracks of Grateful Dead shows from the Internet Archive (`archive.org`).

## Features

- Accepts full `archive.org` show/track URLs or bare identifiers.
- Pulls only `VBR MP3` files (skipping FLAC, Ogg, peaks, spectrograms, and metadata clutter).
- Verifies downloads against Internet Archive file size and MD5 checksums, writing atomically and safely skipping already-verified tracks on re-runs.
- Concurrent downloads (`-j/--jobs`, default `4`) with automatic retries on transient errors.
- Supports batch downloads (`-f/--from-file`), dry-run previews (`--dry-run`), optional title-based filenames (`--rename`), and show search (`--search`).

## Installation

Requires Python 3.10+ (standard library only, no third-party dependencies).

```bash
git clone git@github.com:dbjohnson/gd-dl.git
cd gd-dl
chmod +x gd_dl.py
ln -sf "$PWD/gd_dl.py" ~/.local/bin/gd-dl
```

## Usage

```bash
# Download a show from a full archive.org URL or bare identifier
gd-dl https://archive.org/details/gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16/gd73-11-11d1t01.flac

# Preview tracks and total size without downloading
gd-dl --dry-run gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16

# Download to a custom directory with track-title filenames
gd-dl -o ~/Downloads/gd --rename gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16

# Search archive.org's GratefulDead collection by date or keywords
gd-dl --search 1977-05-08
gd-dl --search "Winterland 1973"

# Download multiple shows listed in a text file (one URL or ID per line)
gd-dl -f shows.txt
```

By default, shows are saved to `~/Music/Grateful Dead/<date> - <venue> [<identifier>]/`.
