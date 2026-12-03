local _, ns = ...

local floor, max, min = math.floor, math.max, math.min
local format, tostring, tonumber, type, ipairs = string.format, tostring, tonumber, type, ipairs

function ns.LoadSnapshots(tag, economyKey, data)
	if type(_G.MERCHANTMASTER_LOAD_SNAPSHOTS) ~= "function" then
		return
	end
	_G.MERCHANTMASTER_LOAD_SNAPSHOTS(tag, economyKey, data)
end

local DEFAULT_DIR = ""
local DEFAULT_PYTHON = "python"

local SERVER_PRESETS = {
	{ key = "Normal-Horde", label = "Normal-Horde (2:114)", rid = 2, hid = 114 },
	{ key = "Normal-Alliance", label = "Normal-Alliance (2:111)", rid = 2, hid = 111 },
	{ key = "Normal-Blackwater", label = "Normal-Blackwater (2:117)", rid = 2, hid = 117 },
	{ key = "PvP-Horde", label = "PvP-Horde (1:113)", rid = 1, hid = 113 },
	{ key = "PvP-Alliance", label = "PvP-Alliance (1:110)", rid = 1, hid = 110 },
	{ key = "PvP-Blackwater", label = "PvP-Blackwater (1:116)", rid = 1, hid = 116 },
	{ key = "RP-Horde", label = "RP-Horde (3:120)", rid = 3, hid = 120 },
	{ key = "RP-Alliance", label = "RP-Alliance (3:119)", rid = 3, hid = 119 },
	{ key = "RP-Blackwater", label = "RP-Blackwater (3:121)", rid = 3, hid = 121 },
	{ key = "RPPvP-Horde", label = "RPPvP-Horde (15:124)", rid = 15, hid = 124 },
	{ key = "RPPvP-Alliance", label = "RPPvP-Alliance (15:123)", rid = 15, hid = 123 },
	{ key = "RPPvP-Blackwater", label = "RPPvP-Blackwater (15:125)", rid = 15, hid = 125 },
	{ key = "custom", label = "Custom (ruleset:house=Economy)" },
}

local function safeStr(v, fallback)
	if type(v) == "string" then
		return v
	end
	return fallback or ""
end

local function quotePS(s)
	return '"' .. tostring(s or ""):gsub('"', '\\"') .. '"'
end

local function buildSetupCommands(cfg)
	local opts = type(cfg) == "table" and cfg or {}
	local osMode = safeStr(opts.osMode, "windows"):lower()
	if osMode ~= "windows" and osMode ~= "linux" and osMode ~= "macos" then
		osMode = "windows"
	end

	local rawPy = safeStr(opts.pythonExe, "")
	local py = rawPy ~= "" and rawPy or DEFAULT_PYTHON
	local snapDir = safeStr(opts.snapDir, "")
	if snapDir == "" then snapDir = safeStr(opts.mmDir, "") end
	if snapDir == "" then snapDir = safeStr(opts.dir, "") end
	if snapDir == "" then snapDir = DEFAULT_DIR end

	local region = safeStr(opts.region, "eu"):lower()
	if region ~= "eu" and region ~= "us" and region ~= "kr" and region ~= "tw" then
		region = "eu"
	end

	local presetKey = safeStr(opts.presetKey, "Normal-Horde")
	local houseArg = "Normal-Horde"
	if presetKey == "custom" then
		local cust = safeStr(opts.customHouse, ""):match("^%s*(.-)%s*$")
		houseArg = cust ~= "" and cust or "2:114=Normal-Horde"
	else
		for _, p in ipairs(SERVER_PRESETS) do
			if p.key == presetKey and p.rid and p.hid then
				houseArg = format("%d:%d=%s", p.rid, p.hid, p.key)
				break
			end
		end
	end

	local intervalMin = max(1, min(1439, floor(tonumber(opts.intervalMin) or 15)))
	local retentionDays = max(7, min(365, floor(tonumber(opts.retentionDays) or 30)))
	local maxExportMB = max(2, min(64, floor(tonumber(opts.maxExportMB) or 32)))
	local dbPath = safeStr(opts.dbPath, ""):match("^%s*(.-)%s*$")
	local outDir = safeStr(opts.outDir, ""):match("^%s*(.-)%s*$")

	local cmdPrefix
	if osMode == "linux" then
		local linuxPy = (rawPy ~= "" and rawPy ~= DEFAULT_PYTHON) and rawPy or "python3"
		if snapDir ~= "" then
			cmdPrefix = format("cd %s && %s -m snapshot_builder ", quotePS(snapDir), quotePS(linuxPy))
		elseif rawPy ~= "" and rawPy ~= DEFAULT_PYTHON then
			cmdPrefix = format("%s -m snapshot_builder ", quotePS(rawPy))
		else
			cmdPrefix = "~/.local/bin/mm-snapshots "
		end
	elseif osMode == "macos" then
		local macPy = (rawPy ~= "" and rawPy ~= DEFAULT_PYTHON) and rawPy or "python3"
		if snapDir ~= "" then
			cmdPrefix = format("cd %s && %s -m snapshot_builder ", quotePS(snapDir), quotePS(macPy))
		elseif macPy ~= "python3" then
			cmdPrefix = format("%s -m snapshot_builder ", quotePS(macPy))
		else
			cmdPrefix = "python3 -m snapshot_builder "
		end
	else
		if snapDir ~= "" then
			cmdPrefix = format("cd %s; & %s -m snapshot_builder ", quotePS(snapDir), quotePS(py))
		elseif py ~= DEFAULT_PYTHON then
			cmdPrefix = format("& %s -m snapshot_builder ", quotePS(py))
		else
			cmdPrefix = "python -m snapshot_builder "
		end
	end
	local guiCmd = cmdPrefix .. "setup-gui"

	local cfgParts = { "configure" }
	if osMode ~= "windows" then
		cfgParts[#cfgParts + 1] = "--prompt-creds"
	end
	cfgParts[#cfgParts + 1] = "--region"
	cfgParts[#cfgParts + 1] = region
	cfgParts[#cfgParts + 1] = "--clear-houses"
	cfgParts[#cfgParts + 1] = "--house"
	cfgParts[#cfgParts + 1] = quotePS(houseArg)
	cfgParts[#cfgParts + 1] = "--every-minutes"
	cfgParts[#cfgParts + 1] = tostring(intervalMin)
	cfgParts[#cfgParts + 1] = "--retention-days"
	cfgParts[#cfgParts + 1] = tostring(retentionDays)
	cfgParts[#cfgParts + 1] = "--max-export-mb"
	cfgParts[#cfgParts + 1] = tostring(maxExportMB)
	if dbPath ~= "" then
		cfgParts[#cfgParts + 1] = "--db-path"
		cfgParts[#cfgParts + 1] = quotePS(dbPath)
	end
	if outDir ~= "" then
		cfgParts[#cfgParts + 1] = "--out-dir"
		cfgParts[#cfgParts + 1] = quotePS(outDir)
	end
	cfgParts[#cfgParts + 1] = "--apply-task"
	cfgParts[#cfgParts + 1] = "--sync-now"
	local configureCmd = cmdPrefix .. table.concat(cfgParts, " ")

	local apiKeyCmd
	if osMode == "windows" then
		apiKeyCmd = table.concat({
			'setx BLIZZARD_CLIENT_ID "<YOUR_CLIENT_ID>";',
			'setx BLIZZARD_CLIENT_SECRET "<YOUR_CLIENT_SECRET>";',
			format("setx BLIZZARD_REGION %s;", region),
			format("%sdiscover --region %s --save-house %s", cmdPrefix, region, quotePS(houseArg)),
		}, "\n")
	else
		apiKeyCmd = table.concat({
			format("%sconfigure --prompt-creds --region %s --house %s", cmdPrefix, region, quotePS(houseArg)),
			format("%sdiscover --region %s --save-house %s", cmdPrefix, region, quotePS(houseArg)),
		}, "\n")
	end

	local discoverCmd = format("%sdiscover --region %s", cmdPrefix, region)

	return {
		guiCmd = guiCmd,
		configureCmd = configureCmd,
		apiKeyCmd = apiKeyCmd,
		discoverCmd = discoverCmd,
		houseSpec = houseArg,
		region = region,
		osMode = osMode,
	}
end

if _G.MerchantMasterAPI and type(_G.MerchantMasterAPI.RegisterSnapshotExtension) == "function" then
	_G.MerchantMasterAPI.RegisterSnapshotExtension({
		apiVersion = 1,
		version = "1.1.0",
		supportsOsMode = true,
		setupEnabled = true,
		overviewEnabled = true,
		dbTablesEnabled = true,
		sniperEnabled = true,
		heatmapEnabled = true,
		tooltipEnabled = true,
		defaultDir = DEFAULT_DIR,
		defaultPython = DEFAULT_PYTHON,
		serverPresets = SERVER_PRESETS,
		buildSetupCommands = buildSetupCommands,
	})
end
