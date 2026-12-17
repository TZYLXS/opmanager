-- QWRT管理器 Lite（opmanager-lite）LuCI 控制器
module("luci.controller.openwrt_manager_lite", package.seeall)

local sys = require "luci.sys"
local fs = require "nixio.fs"

local SERVICE_PATTERN = "[o]pm.lua serve"

local function service_pids()
	local out = sys.exec("pgrep -f '" .. SERVICE_PATTERN .. "' 2>/dev/null") or ""
	local pids = {}
	for line in out:gmatch("[^\r\n]+") do
		local pid = line:match("^%s*(%d+)%s*$")
		if pid then
			pids[#pids + 1] = pid
		end
	end
	return pids
end

local function config_bool(value, default)
	if value == nil then
		return default
	end
	return not (value == "0" or value == "false" or value == "off" or value == "no")
end

local function tail_logs(n)
	local raw = fs.readfile("/tmp/opm-lite/agent.log") or ""
	local lines = {}
	for line in raw:gmatch("[^\r\n]+") do
		lines[#lines + 1] = line
	end
	local tail = {}
	for i = math.max(1, #lines - (n or 30) + 1), #lines do
		tail[#tail + 1] = lines[i]
	end
	return tail
end

function index()
	if not nixio.fs.access("/etc/config/openwrt_manager") then
		return
	end
	entry({"admin", "services", "openwrt_manager_lite"}, cbi("openwrt_manager_lite"), _("QWRT管理器 Lite"), 61).dependent = true
	entry({"admin", "services", "openwrt_manager_lite", "status"}, call("act_status")).leaf = true
	entry({"admin", "services", "openwrt_manager_lite", "restart"}, call("act_restart")).leaf = true
end

function act_status()
	local uci = require("luci.model.uci").cursor()
	local enabled = config_bool(uci:get("openwrt_manager", "main", "enabled"), true)
	local listen = uci:get("openwrt_manager", "main", "listen") or "0.0.0.0:8898"
	local token = uci:get("openwrt_manager", "main", "token") or ""
	local allow_write = config_bool(uci:get("openwrt_manager", "main", "allow_write"), true)
	local firewall_auto = config_bool(uci:get("openwrt_manager", "main", "firewall_auto"), true)
	local firewall_whitelist = uci:get("openwrt_manager", "main", "firewall_whitelist") or ""
	local opm_raw = fs.readfile("/www/opm/opm.lua") or ""
	local version = opm_raw:match('VERSION%s*=%s*"([^"]+)"') or "-"
	local pids = service_pids()

	luci.http.prepare_content("application/json")
	luci.http.write_json({
		ok = true,
		enabled = enabled,
		running = #pids > 0,
		pid = pids[1] or "",
		version = version,
		listen = listen,
		token_set = token ~= "",
		allow_write = allow_write,
		firewall_auto = firewall_auto,
		firewall_whitelist = firewall_whitelist,
		logs = tail_logs(40)
	})
end

function act_restart()
	sys.call("/etc/init.d/openwrt-manager-lite restart >/dev/null 2>&1")
	local pids = service_pids()
	luci.http.prepare_content("application/json")
	luci.http.write_json({
		ok = true,
		running = #pids > 0,
		pid = pids[1] or ""
	})
end