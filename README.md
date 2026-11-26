# MerchantMaster Snapshots

**Optional background price-history helper for [MerchantMaster](https://github.com/JustBenji/MerchantMaster) (World of Warcraft Forever `16001`).**

MerchantMaster works 100% on its own from live in-game Auction House scans. This optional helper runs quietly in the background on **Windows, Linux / Steam Deck, and macOS** using plain Python 3.11+ (no compiled programs, no extra downloads) to keep 30 days of Auction House history, best buy/sell hours, top price listings, and 7-day sales speed up to date inside your WoW AddOns folder.

---

## Requirements

1. **Python 3.11 or newer**
   - **Windows:** Install from [python.org/downloads](https://www.python.org/downloads/) (check *Add Python to PATH* during setup) or run `winget install Python.Python.3.12`.
   - **Linux / Steam Deck:** Python 3.11+ (already included on most modern desktops; if a package is missing, the installer tells you the exact command to run).
   - **macOS:** Install from [python.org/downloads](https://www.python.org/downloads/) or via Homebrew (`brew install python`).
2. **Free Battle.net API Key (`Client ID` + `Client Secret`)** - Create a free client in seconds at [develop.battle.net/access/clients](https://develop.battle.net/access/clients) (any Redirect URL such as `http://localhost` works; it is never called for public Auction House prices).

---

## Windows (1-Line Install)

Open **PowerShell** and paste this single line:

```powershell
py -m pip install --upgrade https://github.com/JustBenji/MerchantMaster-Snapshots/archive/refs/heads/main.zip; py -m snapshot_builder setup-gui
```

> If Windows says `py` is not recognized, replace `py` with `python` in the line above.

### First-Time Setup (3 Clicks)

1. Paste your Battle.net **Client ID** and **Client Secret** (click **Get Free API Key...** if you need one).
2. Confirm your **Region** (`eu`, `us`, `kr`, `tw`), your **Forever Server** (`Normal-Horde`, etc.), and your auto-detected WoW `_forever_\Interface\AddOns\MerchantMaster_Snapshots` folder.
3. Click **Save, Schedule & Sync Now**, then type `/reload` inside World of Warcraft.

---

## Linux & Steam Deck (1-Line Install)

You can inspect or download the plain-text installer at [install_linux.py](https://raw.githubusercontent.com/JustBenji/MerchantMaster-Snapshots/main/install_linux.py), or run it directly in **Terminal** (Konsole on Steam Deck Desktop Mode):

```bash
curl -fsSL https://raw.githubusercontent.com/JustBenji/MerchantMaster-Snapshots/main/install_linux.py -o install_linux.py && python3 install_linux.py
```

What this does for you:

1. Installs MerchantMaster Snapshots cleanly inside its own app folder without touching system packages.
2. Creates a ready-to-use `~/.local/bin/mm-snapshots` command.
3. Automatically looks for your WoW Forever AddOns folder across Wine, Lutris, Heroic, Bottles, and Steam / Steam Deck.
4. Opens the visual Setup window (or switches cleanly to terminal prompts if you are on a screenless machine).

If you ever want to run setup again later:

```bash
~/.local/bin/mm-snapshots setup-gui
```

Or without a graphical window:

```bash
~/.local/bin/mm-snapshots configure --prompt-creds --region eu --house Normal-Horde --apply-task --sync-now
```

---

## macOS (1-Line Install)

Open **Terminal** and run:

```bash
python3 -m pip install --upgrade https://github.com/JustBenji/MerchantMaster-Snapshots/archive/refs/heads/main.zip && python3 -m snapshot_builder setup-gui
```

Follow the same 3-click setup in the window, then type `/reload` inside World of Warcraft.

---

## The Simple 2-Folder Rule

MerchantMaster Snapshots keeps your history and your WoW addon cleanly separated:

1. **Private Data Folder (History & Settings)** - Stored safely outside WoW so your 30-day price history is never lost when you update addons:
   - **Windows:** `%LOCALAPPDATA%\MerchantMaster`
   - **Linux / Steam Deck:** `~/.local/share/MerchantMaster`
   - **macOS:** `~/Library/Application Support/MerchantMaster`
2. **WoW AddOn Folder (Auto-Loaded by WoW)** - The exporter writes directly into `_forever_/Interface/AddOns/MerchantMaster_Snapshots`. No manual copying or in-game folder setup is needed; just `/reload` in WoW to see fresh data.

---

## Everyday Commands

Replace `mm-snapshots` below with `py -m snapshot_builder` on Windows, `~/.local/bin/mm-snapshots` on Linux/Steam Deck, or `python3 -m snapshot_builder` on macOS:

```bash
# Open the visual Setup window
mm-snapshots setup-gui

# Fetch latest Auction House prices and update WoW right now
mm-snapshots sync

# Check database health, last sync age, and background schedule
mm-snapshots status

# Inspect one item's prices and best buy/sell hours (e.g. Black Lotus 13468)
mm-snapshots inspect 13468 --economy Normal-Horde

# Turn on automatic background updates every 15 minutes
mm-snapshots install-task --every-minutes 15
```

---

## Updating & Uninstalling

* **Update:**
  - **Windows:** Re-run the 1-line PowerShell install command above.
  - **Linux / Steam Deck:** Re-run the 1-line `install_linux.py` command above.
  - **macOS:** Re-run the 1-line macOS Terminal command above.
  - Your 30-day price history stays intact on all platforms.
* **Uninstall:**
  - **Windows:**
    ```powershell
    py -m snapshot_builder uninstall-task; py -m pip uninstall -y merchantmaster-snapshots
    ```
  - **Linux / Steam Deck:**
    ```bash
    ~/.local/bin/mm-snapshots uninstall-task && rm -f ~/.local/bin/mm-snapshots
    ```
    (To also remove the app folder and saved price history, delete `~/.local/share/MerchantMaster`.)
  - **macOS:**
    ```bash
    python3 -m snapshot_builder uninstall-task && python3 -m pip uninstall -y merchantmaster-snapshots
    ```

---

## Privacy & Safety

* Uses only built-in Python features (no third-party packages, no compiled binaries).
* Never reads or edits your WoW `SavedVariables` or account settings.
* Your Battle.net API keys are kept private to your user account (Windows User Environment on Windows; a private owner-only file on Linux and macOS) and are never written into WoW files, config files, or sync logs.
* Technical notes are in [`snapshot_builder/README.md`](snapshot_builder/README.md). See [`LICENSE`](LICENSE) for license terms.
