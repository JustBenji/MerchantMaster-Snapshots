# MerchantMasterSync

**Automatic hourly Auction House prices, 30-day history, and 7x24 heatmaps for [MerchantMaster](https://github.com/JustBenji/MerchantMaster) on World of Warcraft Forever (`16001`).**

Download the small standalone **MerchantMasterSync** tray app for Windows, macOS, or Linux / Steam Deck. No Battle.net API keys, no Python setup, and no self-built database are required.

![MerchantMasterSync In Sync](.previews/01-insync.png)

---

## Quick Start

1. Download **MerchantMasterSync** from [GitHub Releases](https://github.com/JustBenji/MerchantMaster-Snapshots/releases/latest):
   * **Windows:** `MerchantMasterSync-Windows.exe`
   * **macOS:** `MerchantMasterSync-macOS.zip`
   * **Linux / Steam Deck:** `MerchantMasterSync-Linux` (mark executable and open)
2. Open the app. It locates your WoW `_forever_` folder automatically (or lets you pick it in one click), pulls the newest prices, and shows a green **In Sync** light.
3. On your very first install, restart WoW once so the game detects the new `MerchantMaster_Snapshots` add-on (after that, `/reload` loads every future update). Open **Console -> Settings -> Database Price Information** inside WoW and pick **MerchantMasterSync**.

---

## Lightweight Sync & Sizes

**MerchantMasterSync** checks the public [MerchantMaster-SnapshotData](https://github.com/JustBenji/MerchantMaster-SnapshotData/releases/tag/snapshots-live) feed every 15 minutes with a tiny header check. If no newer prices are available, it downloads nothing and leaves your WoW files untouched.

When new hourly data is published, it downloads one pre-built file covering all `12` EU Forever realm/faction markets — including latest buyouts, 30-day history, 7x24 demand heatmaps, 6-tier buyout depth, and sales speed — and writes it directly into `Interface/AddOns/MerchantMaster_Snapshots`.

| Item | Size | Notes |
|---|---:|---|
| 15-minute check when unchanged | `0 KB` | Skips downloads and disk writes cleanly |
| Hourly update download | `7.74 MB` | One compressed bundle when new prices arrive |
| WoW add-on folder (`MerchantMaster_Snapshots`) | `22.57 MB` | Written directly inside `Interface/AddOns` (100% 7x24 heatmaps + equipment) |
| Local Sync settings folder | `0.4 KB` | Stores only sync state (no local database) |

---

## App Controls

* **Auto-Sync & Start on Login:** Keeps your in-game Auction House prices up to date quietly from your system tray.
* **Delete Database:** Clears only the synced price data inside `SnapshotData.lua` while keeping `MerchantMaster_Snapshots` intact in your WoW AddOns folder. Click **Sync Now** and type `/reload` to pull fresh prices without needing a full game restart.

![MerchantMasterSync Delete Database](.previews/02-delete-database.png)

* **Uninstall:** Turns off Start on Login, optionally removes the `MerchantMaster_Snapshots` add-on folder (leaving your main **MerchantMaster** add-on and settings safe), and moves the app to your Recycle Bin / Trash.

![MerchantMasterSync Uninstall](.previews/03-uninstall.png)

---

## Switching from the Old Blizzard API Setup

If you previously set up the older scheduled task or Blizzard API script, turn it off once so only **MerchantMasterSync** manages your snapshots:

<details>
<summary>Windows (Click-Only Steps)</summary>

1. Press the **Windows key**, type **Task Scheduler**, and open **Task Scheduler Library**.
2. Find **`MerchantMaster-SnapshotSync`**, right-click it, and click **Delete** (or **Disable**).
3. *(Optional)* Press **Win + R**, type `%LOCALAPPDATA%`, and delete the **`MerchantMaster`** folder to reclaim disk space.
4. *(Optional)* Remove `BLIZZARD_CLIENT_ID` and `BLIZZARD_CLIENT_SECRET` under Windows **Edit environment variables for your account**, and delete your old client at [develop.battle.net/access/clients](https://develop.battle.net/access/clients).

</details>

<details>
<summary>macOS &amp; Linux / Steam Deck</summary>

* **macOS Terminal:**
  ```bash
  python3 -m snapshot_builder uninstall-task 2>/dev/null; launchctl unload "$HOME/Library/LaunchAgents/com.merchantmaster.snapshots.plist" 2>/dev/null; python3 -m pip uninstall -y merchantmaster-snapshots 2>/dev/null; rm -rf "$HOME/Library/Application Support/MerchantMaster" "$HOME/Library/LaunchAgents/com.merchantmaster.snapshots.plist"
  ```
* **Linux / Steam Deck Terminal:**
  ```bash
  ~/.local/bin/mm-snapshots uninstall-task 2>/dev/null; rm -rf ~/.local/bin/mm-snapshots ~/.local/share/MerchantMaster ~/.config/merchantmaster
  ```

</details>

---

## Privacy & Safety

* Never reads or edits your WoW `SavedVariables` or main **MerchantMaster** folder.
* Never asks for your Battle.net login or API keys.
* Verifies every downloaded package checksum before updating WoW files.
* Source-available companion scripts and build files live in this repository under [`LICENSE`](LICENSE).
