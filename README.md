# MerchantMaster Snapshots

**Optional local Auction House snapshot collector and 7x24 market heatmap builder for [MerchantMaster](https://github.com/JustBenji/MerchantMaster) (World of Warcraft Forever `16001`).**

MerchantMaster works 100% standalone from live in-game AH scans. This lightweight companion runs in the background using **pure Python 3.11+ standard library only** (zero compiled executables, zero third-party packages) to keep a rolling 30-day SQLite market database, 7x24 hourly heatmaps, top-6 price depth tiers, and 7-day sales velocity updated automatically inside `Interface\AddOns\MerchantMaster_Snapshots`.

---

## Requirements

1. **Python 3.11 or newer** — Install from [python.org/downloads](https://www.python.org/downloads/) (check *Add Python to PATH* during setup) or run:
   ```powershell
   winget install Python.Python.3.12
   ```
2. **Free Battle.net API Client (`Client ID` + `Client Secret`)** — Create a free client in seconds at [develop.battle.net/access/clients](https://develop.battle.net/access/clients) (any Redirect URI such as `http://localhost` works; it is never called for public Auction House data).

---

## 1-Line PowerShell Install & Setup GUI

Open **PowerShell** and run this single line (uses standard Python `pip` directly from plain-text GitHub source, no `git` required):

```powershell
py -m pip install --upgrade https://github.com/JustBenji/MerchantMaster-Snapshots/archive/refs/heads/main.zip; py -m snapshot_builder setup-gui
```

> If Windows says `py` is not recognized, use `python -m pip install --upgrade https://github.com/JustBenji/MerchantMaster-Snapshots/archive/refs/heads/main.zip; python -m snapshot_builder setup-gui` instead.

### First-Time Setup (3 Clicks)

1. Paste your Battle.net **Client ID** and **Client Secret** (stored strictly in your Windows `HKCU\Environment`, never in files or logs; click **Get Free API Key...** if you need one).
2. Confirm your **Region** (`eu`, `us`, `kr`, `tw`) and **Forever Server** preset (`Normal-Horde`, etc.), plus your auto-detected `_forever_\Interface\AddOns\MerchantMaster_Snapshots` path (click **Browse...** if WoW is in a custom folder).
3. Click **Save, Schedule & Sync Now**, then type `/reload` inside World of Warcraft.

**No in-game folder setup is needed.** The exporter writes `Interface\AddOns\MerchantMaster_Snapshots` directly where WoW expects LoadOnDemand addons, so MerchantMaster detects and loads your snapshots automatically.

---

## CLI Reference

```powershell
# Launch visual Setup & Runner Console
py -m snapshot_builder setup-gui

# Poll Blizzard API now and export SnapshotData.lua
py -m snapshot_builder sync

# Discover WoW Forever ruleset/house IDs
py -m snapshot_builder discover --region eu

# Inspect database health, coverage, and scheduled task status
py -m snapshot_builder status

# Inspect one item (e.g. Black Lotus 13468)
py -m snapshot_builder inspect 13468 --economy Normal-Horde

# Register or update the 24/7 hidden Windows scheduled task (default: 15 min)
py -m snapshot_builder install-task --every-minutes 15
```

---

## Updating & Uninstalling

*   **Update:** Re-run the 1-line `pip install --upgrade ...` command above. Your SQLite history in `%LOCALAPPDATA%\MerchantMaster\` stays intact.
*   **Uninstall:**
    ```powershell
    py -m snapshot_builder uninstall-task; py -m pip uninstall -y merchantmaster-snapshots
    ```

---

## Privacy & Security Guardrails

*   Zero third-party Python dependencies (`sqlite3`, `urllib.request`, `tkinter`, `gzip`, `json`, `argparse` stdlib only).
*   Never reads or modifies `WTF\Account\...\SavedVariables`.
*   Never writes or logs Blizzard OAuth credentials or tokens to disk (`%LOCALAPPDATA%\MerchantMaster\sync.log`, `SnapshotData.lua`, `runner_config.json`).
*   Detailed architecture notes are documented in [`snapshot_builder/README.md`](snapshot_builder/README.md). See [`LICENSE`](LICENSE) for license terms.
