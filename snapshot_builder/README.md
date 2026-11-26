# MerchantMaster Local Snapshot Builder

Pure Python 3.11 standard-library Blizzard Forever snapshot collector, 30-day SQLite store, and atomic Lua exporter for the companion `MerchantMaster_Snapshots` addon.

## Architecture

- **Zero external Python dependencies:** Runs with Python 3.11+ using only stdlib (`sqlite3`, `urllib.request`, `gzip`, `json`, `argparse`, `unittest`).
- **Companion Data Addon (`MerchantMaster_Snapshots`):** Kept outside the `MerchantMaster` repo so `MerchantMaster.toc` stays clean and generated hourly data never enters release zips.
- **Local SQLite WAL DB:** `%LOCALAPPDATA%\MerchantMaster\snapshots.sqlite3` (override via `--db` or `MERCHANTMASTER_SNAPSHOT_DB`). Retains a rolling 30-day window, builds 7x24 day-of-week x hour heatmaps, stores top-6 order-book price-depth tiers (`item_depth`), and diffs consecutive Blizzard snapshots (`prev_blizzard_lots` -> `velocity_obs` + `velocity_windows` -> 7-day rolling `item_velocity`).
- **Wire Tags (`SYSTEM`, `META`, `LATEST`, `DEPTH`, `VELOCITY`, `HEAT24`, `HEAT7X24`):**
  - `DEPTH`: Top-6 ascending merged `(unit_price, total_qty)` tiers per item (`<id>:<p1B32>,<q1B32>|<p2B32>,<q2B32>|...`), catalog items prioritized first, respecting `MAX_EXPORT_BYTES`.
  - `VELOCITY`: 7-day rolling Blizzard sales velocity (`<id>:<estDailyX1000B32>,<obsHoursB32>,<confB32>,<raw7dB32>`) derived from `LONG`/`VERY_LONG` (and `MEDIUM` when `dt <= 0.5h`) auction-ID disappearances or stack shrinks across `0.25h <= dt <= 6.0h` windows. Weights: floor up `1.0`, flat `0.55`, down `0.20`, cancel-repost noise cap `0.05` (when `new_min < prev_min` and `new_qty >= prev_qty`), and single-unit gear price-tier clearing `0.85` (when `qty == 1` lot vanishes and cumulative supply at `<= unit_price` shrank).
  - `META`: Includes `velocityObsHours` (distinct valid Blizzard diff hours in trailing 7d) so Lua distinguishes observed-0 clears from unobserved items.
- **24/7 Background Survival:**
  - `install-task` registers a per-user UTF-16 Windows Task Scheduler XML (`schtasks /Create /TN ... /XML ... /F`) with both `<LogonTrigger>` and indefinite `<TimeTrigger>` (`PT15M` or configurable `PT<N>M`/`PT1H`), `<StartWhenAvailable>true</StartWhenAvailable>`, `<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>`, `<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>`, `<ExecutionTimeLimit>PT10M</ExecutionTimeLimit>`, and `<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>`, executing `pythonw.exe` silently.
  - Rotating background sync log at `%LOCALAPPDATA%\MerchantMaster\sync.log` (`1 MB x 3`, never logging credentials/tokens).
  - Exception isolation in `sync` (`URLError`, `IncompleteRead`, `TimeoutError`, `OSError`, `RuntimeError`) logs `status='error'` to `sync_runs` + `sync.log` cleanly without leaking credentials.
- **Atomic Live Updates:** Writes a unique temp file, calls `flush()` + `os.fsync()`, then swaps via `os.replace()` with retry on Windows `PermissionError`. Run `/reload` in WoW to load refreshed data without restarting the client.

## CLI Usage

After installing via `pip` (or from the repository root):

```powershell
# Poll Blizzard Forever API (uses BLIZZARD_HOUSE_MAP or %LOCALAPPDATA%\MerchantMaster\house_map.json) + export SnapshotData.lua
python -m snapshot_builder sync

# Discover Blizzard Forever rulesets & auction house IDs (and optionally save a non-secret mapping)
python -m snapshot_builder discover --region eu
python -m snapshot_builder discover --region eu --save-house 2:114=Normal-Horde

# Inspect DB health, coverage, depth/velocity counts, export file size, and scheduled task status
python -m snapshot_builder status

# Inspect one item (e.g. Black Lotus 13468: latest prices, top-6 depth tiers, 7d velocity, 7x24 heatmap)
python -m snapshot_builder inspect 13468 --economy Normal-Horde

# Re-export SnapshotData.lua without polling
python -m snapshot_builder export

# Preview or register per-user Windows Scheduled Task (default: every 15 minutes, runs pythonw.exe hidden)
python -m snapshot_builder install-task --every-minutes 15 --dry-run
python -m snapshot_builder install-task --every-minutes 15
# Hourly mode (uses PT1H)
python -m snapshot_builder install-task --every-minutes 60
python -m snapshot_builder uninstall-task
```

## Blizzard Official Game Data API (WoW: Forever)

Configure credentials strictly as Windows User environment variables (e.g. `setx` or `configure --prompt-creds`) or session env vars -- never commit or store them in files:

- `BLIZZARD_CLIENT_ID` (read from `os.environ`, with read-only fallback to Windows `HKCU\Environment`)
- `BLIZZARD_CLIENT_SECRET` (read from `os.environ`, with read-only fallback to Windows `HKCU\Environment`)
- `BLIZZARD_REGION` (optional, default `eu`)
- `BLIZZARD_HOUSE_MAP` (optional JSON string or path; when unset, automatically loads non-secret `%LOCALAPPDATA%\MerchantMaster\house_map.json` if present)
- `MERCHANTMASTER_ADDONS_DIR` (optional override for the WoW `Interface\AddOns` directory)

### Discovered WoW: Forever EU Rulesets & Houses (`dynamic-forever-eu`)

- **Rulesets:** `1` = PvP, `2` = Normal, `3` = Roleplay, `15` = Roleplay PvP.
- **Houses:** Every ruleset index exposes the same 15 global house IDs (`110..121`, `123..125`; `112`/`115`/`118` are currently empty).
- **Verified `Normal-Horde` Mapping:** `2:114` (`Normal` ruleset, `Horde Auction House` #114). Save with `python -m snapshot_builder discover --save-house 2:114=Normal-Horde`.
- **Other Active EU Forever Houses:** PvP cluster (`110` Alliance, `113` Horde, `116` Blackwater), Normal cluster (`111` Alliance, `114` Horde, `117` Blackwater), Roleplay / RP-PvP clusters (`119` Alliance, `120` Horde, `121` Blackwater, `123` Alliance, `124` Horde, `125` Blackwater).

## Security & Privacy Guardrails

- Never reads or modifies `WTF\Account\...\SavedVariables` or `AddOns_Backup\`.
- Never logs, prints, or persists `BLIZZARD_CLIENT_ID`, `BLIZZARD_CLIENT_SECRET`, or OAuth tokens.
- Emits pure ASCII, UTF-8 without BOM (`BAD_GLYPHS=0`).
