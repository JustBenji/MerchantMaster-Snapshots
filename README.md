# MerchantMasterSync (by MerchantMaster)

**1-click automatic price-history & 7x24 heatmap sync companion for [MerchantMaster](https://github.com/JustBenji/MerchantMaster) (World of Warcraft Forever `16001`).**

Download the small standalone **`MerchantMasterSync`** tray app for **Windows, Linux / Steam Deck, or macOS** — no Python, no API keys, and no terminal commands required.

---

## Easiest Option: Portable Desktop App (No Install Script Needed)

1. Download **`MerchantMasterSync`** from [GitHub Releases](https://github.com/JustBenji/MerchantMaster-Snapshots/releases/latest):
   - **Windows:** `MerchantMasterSync-Windows.exe`
   - **Linux / Steam Deck:** `MerchantMasterSync-Linux` (`chmod +x MerchantMasterSync-Linux` and double-click)
   - **macOS:** `MerchantMasterSync-macOS.zip`
2. Double-click to launch. It finds your WoW `_forever_` folder automatically (or lets you pick it in one click), checks GitHub every 15 minutes with `< 1 KB` ultra-light conditional checks (skipping disk writes when nothing changed), and turns **green (`In Sync`)** in your system tray.
3. Open WoW or type `/reload` to load the newest auction prices.

---

## SnapshotMaker V2 Sync Modes (Under the Hood)

Choose how you want to keep your local SQLite database and `SnapshotData.lua` updated:

1. **GitHub Community Sync (V2 — No API Key Needed)** *(easiest)*
   - Zero Battle.net Developer account or API key setup.
   - Reads `manifest.json` from the public rolling `snapshots-live` GitHub Release (default repo: `JustBenji/MerchantMaster-SnapshotData`), verifies every package's **SHA256** before touching your database, and downloads **only missing completed days and missing hours from today**.
   - Example: if your PC was offline from 07:00 to 11:00 UTC, your next sync downloads **only the 4 missing hourly files** (`08`, `09`, `10`, `11`), merges them into your local 30-day rolling SQLite database, rebuilds heatmaps, and writes `SnapshotData.lua`.
2. **Direct Battle.net API Mode**
   - Polls Blizzard's Forever Auction House API directly from your PC using your own free Battle.net Client ID & Client Secret (see the step-by-step guide below).
3. **Publisher Mode (Blizzard + GitHub Release)**
   - Polls Blizzard's API locally AND publishes incremental daily/hourly `.csv.gz` packages + `manifest.json` to your own GitHub Releases data repository (or run it hands-free via GitHub Actions using [`docs/github-data-repo-workflow.yml`](docs/github-data-repo-workflow.yml)).

---

## Download & Storage Sizes (Decimal KB / MB / GB)

All sizes reported by SnapshotMaker V2 use standard decimal units (`1 KB = 1,000 B`, `1 MB = 1,000 KB`, `1 GB = 1,000 MB`).

| Item | Typical Size | Notes |
|---|---:|---|
| `manifest.json` index | 8 KB – 15 KB | Checked on every GitHub V2 sync |
| Single hourly delta (`mm-hour-YYYY-MM-DD-HH.csv.gz`) | 100 KB – 350 KB | Downloaded only for missing hours today |
| 4-hour PC-off catch-up (4 hourly files + meta) | 550 KB – 1.9 MB | Skips all already-synced hours and days |
| Single compacted day (`mm-day-YYYY-MM-DD.csv.gz`) | 1.5 MB – 3.5 MB | Downloaded once per missing UTC day |
| Latest depth & velocity (`mm-meta-latest.json.gz`) | 150 KB – 500 KB | Refreshed when latest snapshot updates |
| Cold first pull (full 30-day rolling history) | 45 MB – 110 MB | One-time download; re-syncs transfer 0 B when unchanged |
| Local 30-day SQLite DB (`snapshots.sqlite3`) | 150 MB – 350 MB | Stored in your private user data folder, auto-pruned at 30 days |
| Exported WoW file (`SnapshotData.lua`) | 4 MB – 8.4 MB | Written to `AddOns/MerchantMaster_Snapshots` |

---

## Requirements

1. **Python 3.11 or newer**
   - **Windows:** Install from [python.org/downloads](https://www.python.org/downloads/) (check *Add Python to PATH* during setup) or run `winget install Python.Python.3.12`.
   - **Linux / Steam Deck:** Python 3.11+ (already included on most modern desktops; if a package is missing, the installer tells you the exact command to run).
   - **macOS:** Install from [python.org/downloads](https://www.python.org/downloads/) or via Homebrew (`brew install python`).
2. **Optional Battle.net API Key** — **Not required** for GitHub Community Sync (V2). Only needed if you choose **Direct Battle.net API** or **Publisher** mode.

---

## Quick Start: 1-Line GitHub Auto-Sync (Zero API Key)

Most players only need **one command**. No Battle.net Developer account, no API keys, and no manual folder copying are needed: it installs the stdlib-only helper, finds your WoW Forever `_forever_/Interface/AddOns` folder, downloads all 30 days of snapshot history from `JustBenji/MerchantMaster-SnapshotData` (SHA256 verified), schedules 15-minute catch-up syncs, and writes `MerchantMaster_Snapshots/SnapshotData.lua`.

### Windows (PowerShell)

Requires Python 3.11+ (`winget install Python.Python.3.12` or [python.org/downloads](https://www.python.org/downloads/) with *Add Python to PATH*). Paste this single line into **PowerShell**:

```powershell
py -m pip install --upgrade https://github.com/JustBenji/MerchantMaster-Snapshots/archive/refs/heads/main.zip; py -m snapshot_builder configure --sync-mode github --apply-task --sync-now
```

> If Windows says `py` is not recognized, replace `py` with `python`.

### Linux & Steam Deck (Terminal / Konsole)

Auto-detects Wine, Lutris (native & Flatpak), Heroic, Bottles, and Steam / Steam Deck Proton prefixes, installs into `~/.local/share/MerchantMaster`, creates `~/.local/bin/mm-snapshots`, configures a `systemd --user` timer (`cron` fallback), and runs the first pull automatically:

```bash
curl -fsSL https://raw.githubusercontent.com/JustBenji/MerchantMaster-Snapshots/main/install_linux.py -o /tmp/mm_install.py && python3 /tmp/mm_install.py && rm -f /tmp/mm_install.py
```

* Custom AddOns path (optional): pass `--addons-dir "/path/to/WoW/_forever_/Interface/AddOns"` after `install_linux.py`.
* Non-interactive install without syncing yet (CI / headless): pass `--non-interactive`.

### macOS (Terminal)

```bash
python3 -m pip install --upgrade https://github.com/JustBenji/MerchantMaster-Snapshots/archive/refs/heads/main.zip && python3 -m snapshot_builder configure --sync-mode github --apply-task --sync-now
```

Then type `/reload` inside World of Warcraft (and make sure **MerchantMaster_Snapshots** is enabled on the character login AddOns screen).

### Preview, Rebuild & Turn Off Commands

| Action | Windows (PowerShell) | Linux / Steam Deck | macOS |
|---|---|---|---|
| **Check Status** | `py -m snapshot_builder status` | `~/.local/bin/mm-snapshots status` | `python3 -m snapshot_builder status` |
| **Preview Missing Data** | `py -m snapshot_builder pull-github --check-only` | `~/.local/bin/mm-snapshots pull-github --check-only` | `python3 -m snapshot_builder pull-github --check-only` |
| **Rebuild Snapshot DB** | `py -m snapshot_builder sync --source github --force` | `~/.local/bin/mm-snapshots sync --source github --force` | `python3 -m snapshot_builder sync --source github --force` |
| **Turn Off Auto-Sync** | `py -m snapshot_builder uninstall-task` | `~/.local/bin/mm-snapshots uninstall-task` | `python3 -m snapshot_builder uninstall-task` |
| **Visual Setup Window** | `py -m snapshot_builder setup-gui` | `~/.local/bin/mm-snapshots setup-gui` | `python3 -m snapshot_builder setup-gui` |

---

## Advanced: Self-Hosted Direct Battle.net API & Publisher Mode

Only needed if you want to build and publish your own snapshot feed instead of syncing from the community release:

### 1. Open the Battle.net Developer Portal

Sign in at [develop.battle.net/access/clients](https://develop.battle.net/access/clients) with your Battle.net account and click **+ Create Client**.

![Battle.net Developer Portal — click + Create Client](.previews/bnet-api-01-create-client.png)

### 2. Fill Out the Client Form

* **Client Name:** Pick a **globally unique** name (for example `MerchantMaster-YourName`). Blizzard's portal can return **Error 500** if someone else already registered that exact name.
* **Redirect URLs** and **Service URL:** Leave both empty, and tick **I do not have a service URL for this client.**
* **Intended Use:** Briefly describe your personal use (for example `Personal local market database`), then click **Save**.

![Battle.net Create Client form](.previews/bnet-api-02-client-form.jpg)

### 3. Copy Your Client ID & Client Secret

Open your newly created client, copy the **Client ID**, click **Show Secret** to copy the **Client Secret**, and keep both private.

> **Activation Note:** Newly created Battle.net API keys can take **up to 10 minutes** to activate across Blizzard's OAuth servers. If your first test returns an auth error right after creation, wait a few minutes and click **Test & First Pull** again.

![Battle.net Client ID and Show Secret](.previews/bnet-api-03-credentials.png)

### 4. Paste Credentials & Click **Test & First Pull**

Open the Setup GUI (`py -m snapshot_builder setup-gui` on Windows, `~/.local/bin/mm-snapshots setup-gui` on Linux/Steam Deck, or `python3 -m snapshot_builder setup-gui` on macOS):

1. Set **Sync Mode** to **Direct Battle.net API** and paste your **Client ID** and **Client Secret** in Section 1.
2. Confirm your **Region** (`eu`, `us`, `kr`, `tw`), your **Forever Server** (e.g. `Normal-Horde (2:114)`), and your auto-detected `_forever_\Interface\AddOns\MerchantMaster_Snapshots` folder.
3. Click **Test & First Pull** to verify your Battle.net API key, pull your first live Auction House snapshot, and write `SnapshotData.lua`. When the green banner confirms setup, click **Save, Schedule & Sync Now**, then type `/reload` in WoW.

![MerchantMaster Setup & Runner Console after Test & First Pull](.previews/bnet-api-04-setup-gui.png)

---

## Publisher Mode & Separate Data Repository (GitHub Actions)

Want to host your own public or guild SnapshotData V2 release feed?

1. Create a separate GitHub data repository (for example `YourUser/MerchantMaster-SnapshotData`).
2. Copy [`docs/github-data-repo-workflow.yml`](docs/github-data-repo-workflow.yml) into `.github/workflows/publish-snapshots.yml` in that data repository.
3. Add repository secrets `BLIZZARD_CLIENT_ID` and `BLIZZARD_CLIENT_SECRET` (and optional variables `BLIZZARD_REGION` / `BLIZZARD_HOUSE_MAP`).
4. The workflow runs hourly at `:15 UTC` (or manually via **Run workflow**), restores rolling 30-day history, polls Blizzard's API, builds compacted daily + hourly `.csv.gz` packages + `manifest.json`, and uploads only changed assets to the rolling `snapshots-live` GitHub Release using `secrets.GITHUB_TOKEN` (`permissions: contents: write`).

You can also publish manually from a local database:

```bash
# Dry-run: build local 30-day rolling bundle without calling GitHub API
mm-snapshots publish-github --repo YourUser/MerchantMaster-SnapshotData --tag snapshots-live --stage-dir ./stage --dry-run

# Live publish (reads GITHUB_TOKEN from environment)
mm-snapshots publish-github --repo YourUser/MerchantMaster-SnapshotData --tag snapshots-live

# Poll Blizzard AND publish in one pass (skips publish with a warning if GITHUB_TOKEN is unset)
mm-snapshots sync --source publisher
```

---

## The Simple 2-Folder Rule

MerchantMaster Snapshots keeps your history and your WoW addon cleanly separated:

1. **Private Data Folder (History & Settings)** — Stored safely outside WoW so your 30-day price history is never lost when you update addons:
   - **Windows:** `%LOCALAPPDATA%\MerchantMaster`
   - **Linux / Steam Deck:** `~/.local/share/MerchantMaster`
   - **macOS:** `~/Library/Application Support/MerchantMaster`
2. **WoW AddOn Folder (Auto-Loaded by WoW)** — The exporter writes directly into `_forever_/Interface/AddOns/MerchantMaster_Snapshots`. No manual copying or in-game folder setup is needed; just `/reload` in WoW to see fresh data.

---

## Everyday Commands

Replace `mm-snapshots` below with `py -m snapshot_builder` on Windows, `~/.local/bin/mm-snapshots` on Linux/Steam Deck, or `python3 -m snapshot_builder` on macOS:

```bash
# Open the visual Setup window
mm-snapshots setup-gui

# Pull missing daily/hourly packages from GitHub Releases (V2, no API key)
mm-snapshots pull-github

# Preview missing days/hours and download size without writing to DB
mm-snapshots pull-github --check-only

# Run configured sync mode (github, blizzard, or publisher) and update WoW right now
mm-snapshots sync

# Override sync mode for a single run
mm-snapshots sync --source github

# Check database health, last sync age, and OS background scheduler status
mm-snapshots status

# Inspect one item's prices and best buy/sell hours (e.g. Black Lotus 13468)
mm-snapshots inspect 13468 --economy Normal-Horde

# Register OS background scheduler (Windows Task Scheduler / systemd timer / launchd)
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

* Uses only built-in Python standard-library features (zero third-party packages, zero compiled binaries).
* Never reads or edits your WoW `SavedVariables` or account settings.
* Every GitHub V2 package is validated for safe filenames (no path traversal) and verified against its **SHA256** checksum before touching SQLite.
* Battle.net API keys and GitHub tokens are never written into WoW files, `runner_config.json`, or `sync.log` (all token/secret patterns including `ghp_*`, `github_pat_*`, `GITHUB_TOKEN`, `token=...`, and `Bearer`/`Basic` headers are automatically redacted).
* Technical notes are in [`snapshot_builder/README.md`](snapshot_builder/README.md). See [`LICENSE`](LICENSE) for license terms.
