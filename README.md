# Moonfin Discord RPC

A lightweight, cross-platform system tray companion app that displays what you are watching or listening to in **Moonfin** (via a Jellyfin server) as **Discord Rich Presence** — complete with episode/movie artwork, a live progress bar, the official Moonfin badge, and quick Play/Pause remote controls.

Because it polls your Jellyfin server directly and talks to Discord Desktop over official local IPC, it works even when you are watching on an **Nvidia Shield, Android TV, Apple TV, Smart TV, Roku, or mobile** — you do not need Moonfin running on the same device (however Discord must be running on the device you are using the app on).

## Features

- **Cross-device scrobbling:** Picks up playback from any Moonfin/Jellyfin client on your account (TV, mobile, desktop, or web).
- **Rich Presence with reliable artwork:** Shows `Watching Moonfin` (movies, TV episodes, live TV) or `Listening to Moonfin` (music), live progress timestamps, cover art from your Jellyfin server, and a Discord-hosted Moonfin icon.
- **Clean pause behavior:** Automatically clears your Discord status when playback is paused and restores it when you resume.
- **System tray icon & controls:**
  - Dimmed grayscale icon when Discord RPC is disabled; full-color icon when active.
  - **Pause Media/Resume Media** directly from the tray menu.
  - **Enable/Disable Discord RPC** toggle.
  - Built-in **Settings** dialog with masked API key input and a **Test Connection** button.
- **100% Discord ToS-safe:** Uses Discord Desktop's official local IPC socket — no Discord login, user token, or Developer Portal setup required.

## Screenshots

Moonfin detected but no playback:

<img width="300" alt="1-2026-11-26_23-13-38" src="https://github.com/user-attachments/assets/bdf163e9-fe47-4caf-afdf-a6dd0aa3fdd4" />

Moonfin detected, with playback active:

<img width="450" alt="2-2026-11-26_23-14-19" src="https://github.com/user-attachments/assets/301a5477-8a36-4024-847f-f4c2ba3185de" />

Moonfin Discord RPC Settings menu:

<img width="300" alt="3-2026-11-26_23-12-49" src="https://github.com/user-attachments/assets/e10edbb0-1e26-4b5a-bddd-a87aeaf29d7a" />

Moonfin Discord Now Playing view:

<img width="300" alt="4-2026-11-26_22-43-48_Discord" src="https://github.com/user-attachments/assets/f2ddced9-c5bc-4602-b075-0545f4eded24" />


## Installation

### Option 1: Download Pre-Built Release (Recommended)

Download the latest release for your OS from the **Releases** page:

- **Windows:** `MoonfinDiscordRPC-Windows-x64.zip` (unzip and run `MoonfinDiscordRPC.exe` inside the extracted folder)
- **macOS:** `MoonfinDiscordRPC-macOS.zip` (unzip and move `MoonfinDiscordRPC.app` to Applications)
- **Linux:** `MoonfinDiscordRPC-Linux-x64` (`chmod +x MoonfinDiscordRPC-Linux-x64`)

> [!NOTE]
> Because these binaries are unsigned, Windows SmartScreen or macOS Gatekeeper may show a first-run warning ("More info → Run anyway" on Windows, or Right-click → Open on macOS).

### Option 2: Run from Source (Python 3.10+)

1. Clone this repository:

   ```bash
   git clone https://github.com/mattsigal/MoonfinDiscordRPC.git
   cd MoonfinDiscordRPC
   ```

2. On **Windows**, no third-party Python packages are required (pure standard library). Run directly:

   ```powershell
   pythonw moonfin_rpc.py
   ```

3. On **macOS / Linux**, install the tray dependencies (`pystray` and `pillow`), then run:

   ```bash
   pip install pystray pillow
   python3 moonfin_rpc.py
   ```

*(You can also pass `--no-tray` on any OS to run headlessly in a terminal.)*

## Setup

To activate the connection, you need three details from your Jellyfin server:

1. **Create a Jellyfin API Key:**
   - Open your Jellyfin web dashboard → **API Keys** → click **`+`**.
   - Name it `MoonfinDiscordRPC` and copy the generated key.
2. **Launch Moonfin Discord RPC:**
   - On first launch, the **Settings** window opens automatically (you can reopen it anytime from the tray menu via **Settings**).
3. **Enter your settings:**
   - **Jellyfin Server URL:** Your Jellyfin URL (e.g., `https://jellyfin.example.com`). *Tip: Using a public HTTPS URL lets Discord's image proxy display movie posters and episode thumbnails.*
   - **Jellyfin API Key:** Paste the key from step 1 (masked in the UI).
   - **Jellyfin Username:** Your Jellyfin account username (so only *your* playback is scrobbled).
   - **Client Filter (optional):** Leave blank to scrobble all Jellyfin apps, or enter `Moonfin` to scrobble Moonfin clients only.
   - **Poll Interval (2–60 seconds):** How often to check Jellyfin for playback changes (default `10` seconds).
   - **MDBList API Key (optional):** If provided, movie and show posters are resolved first via MDBList (using your Jellyfin item's TMDB/IMDb ID). Without a key, posters automatically resolve via the public IMDb poster CDN (`images.metahub.space`) with no uploads required.
   - **Fallback temporary host (optional, off by default):** Only needed for non-IMDb items (such as music albums or home videos) on LAN-only or firewalled servers; uploads a temporary expiring thumbnail (`uguu.se` → `litterbox.catbox.moe`).
   - **Keep Discord status visible while paused (optional, off by default):** Keeps the Rich Presence active on Discord while playback is paused instead of clearing it immediately.
4. Click **Test Connection** to verify the connection, then click **Save**.

Settings are saved locally in your OS user configuration folder:

- **Windows:** `%APPDATA%\MoonfinDiscordRPC\config.env`
- **macOS:** `~/Library/Application Support/MoonfinDiscordRPC/config.env`
- **Linux:** `~/.config/MoonfinDiscordRPC/config.env`

## Running at Startup

- **Windows:** Press `Win + R`, type `shell:startup`, and place a shortcut to `MoonfinDiscordRPC.exe` inside.
- **macOS:** Go to **System Settings → General → Login Items** and add `MoonfinDiscordRPC.app`.
- **Linux:** Add a `.desktop` entry in `~/.config/autostart/` pointing to `MoonfinDiscordRPC-Linux-x64`.

## Requirements & Notes

- **Discord Desktop** must be running on the machine running this app, with **User Settings → Activity Privacy → Share my detected activity with others** enabled.
- Running the app on multiple computers (e.g., a home desktop and a laptop) is completely safe — Discord automatically merges identical Rich Presence across your desktop sessions.
- Keep your `config.env`/`.env` private; it contains your Jellyfin API key!
