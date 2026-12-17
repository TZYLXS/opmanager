#!/usr/bin/lua
-- opmanager-lite: small Lua CGI agent compatible with OpenWrt/QWRT manager.
-- Targets routers with tiny overlay; uses existing uhttpd + Lua 5.1 + ubus + iwinfo.

local VERSION = "1.3.9-lite"
local SERVICE = "openwrt-manager-agent"
local CFG_PATH = "/etc/config/openwrt_manager"
local STATE_DIR = "/tmp/opm-lite"
local PORT = 8898
local http_json_request
local bridge_node

local jsonc = require("luci.jsonc")
local ubus = require("ubus")
local nixio = require("nixio")

local ARRAY_MT = { __jsontype = "array" }
local NULL = { __jsontype = "null" }
local function arr(t) return setmetatable(t or {}, ARRAY_MT) end
local function null() return NULL end

-- Per-request context used by the standalone Lua HTTP server (and CGI fallback).
local CTX = nil

-- ---------------------------------------------------------------------------
-- JSON encoder (distinguishes empty object {} from empty array [])
-- ---------------------------------------------------------------------------
local function is_array(t)
    if getmetatable(t) == ARRAY_MT then return true end
    local n = 0
    for k in pairs(t) do
        if type(k) ~= "number" then return false end
        n = n + 1
    end
    if n == 0 then return false end
    for i = 1, #t do
        if t[i] == nil then return false end
    end
    return n == #t
end

local function json_escape(s)
    s = tostring(s):gsub("[%z\1-\31\\\"]", function(c)
        if c == '"' then return '\\"'
        elseif c == '\\' then return '\\\\'
        elseif c == '\n' then return '\\n'
        elseif c == '\r' then return '\\r'
        elseif c == '\t' then return '\\t'
        else return string.format("\\u%04x", string.byte(c)) end
    end)
    return '"' .. s .. '"'
end

local function json_encode(v)
    local tv = type(v)
    if tv == "nil" then return "null"
    elseif tv == "boolean" then return v and "true" or "false"
    elseif tv == "number" then
        if v ~= v or v == math.huge or v == -math.huge then return "null" end
        if math.floor(v) == v then return string.format("%.0f", v) end
        return tostring(v)
    elseif tv == "string" then return json_escape(v)
    elseif tv == "table" then
        if v == NULL then return "null" end
        if is_array(v) then
            local out = {}
            for i = 1, #v do out[i] = json_encode(v[i]) end
            return "[" .. table.concat(out, ",") .. "]"
        else
            local keys = {}
            for k in pairs(v) do keys[#keys + 1] = tostring(k) end
            table.sort(keys)
            local out = {}
            for _, k in ipairs(keys) do
                local val = v[k]
                if val ~= nil then
                    out[#out + 1] = json_escape(k) .. ":" .. json_encode(val)
                end
            end
            return "{" .. table.concat(out, ",") .. "}"
        end
    end
    return "null"
end

-- ---------------------------------------------------------------------------
-- Basic helpers
-- ---------------------------------------------------------------------------
local function trim(s)
    if s == nil then return "" end
    return (tostring(s):gsub("^%s+", ""):gsub("%s+$", ""):gsub("%z", ""))
end

local function read_file(path)
    local f = io.open(path, "r")
    if not f then return "" end
    local d = f:read("*a") or ""
    f:close()
    return d
end

local function write_file(path, data)
    local f = io.open(path, "w")
    if not f then return false end
    f:write(data)
    f:close()
    return true
end

local function file_exists(path)
    local f = io.open(path, "r")
    if f then f:close(); return true end
    return false
end

local function sh_quote(s)
    return "'" .. tostring(s):gsub("'", "'\\''") .. "'"
end

local function sh(cmd)
    local p = io.popen(cmd .. " 2>/dev/null")
    if not p then return "" end
    local out = p:read("*a") or ""
    p:close()
    return out
end

local function run_cmd(cmd)
    local rc = os.execute(cmd)
    return rc == 0 or rc == true
end

local function first_nonempty(...)
    local n = select("#", ...)
    for i = 1, n do
        local v = trim(select(i, ...))
        if v ~= "" then return v end
    end
    return ""
end

local function read_int(path, default)
    local v = tonumber(trim(read_file(path)))
    if v == nil then return default or 0 end
    return v
end

local function round1(v)
    return math.floor(v * 10 + 0.5) / 10
end

local function bool_from(v)
    if type(v) == "boolean" then return v end
    if type(v) == "number" then return v ~= 0 end
    local s = tostring(v or ""):lower()
    return s == "1" or s == "true" or s == "on" or s == "yes" or s == "enabled"
end

local function have_flag(v, f)
    if not v or not f or f == 0 then return false end
    return math.floor(v / f) % 2 == 1
end

local function log_line(msg)
    os.execute("mkdir -p " .. STATE_DIR)
    local path = STATE_DIR .. "/agent.log"
    local f = io.open(path, "a")
    if f then
        f:write(os.date("%Y-%m-%dT%H:%M:%S ") .. msg .. "\n")
        f:close()
    end
end

-- ---------------------------------------------------------------------------
-- Minimal HTTP JSON client (used for pushing traffic backup to NAS manager)
-- ---------------------------------------------------------------------------
local function mono_ms()
    local ok, sec, usec = pcall(nixio.gettimeofday)
    if ok and sec then
        return sec * 1000 + math.floor((usec or 0) / 1000)
    end
    return os.time() * 1000
end

local function parse_http_url(url)
    local raw = trim(url or "")
    local rest = raw:match("^http://(.+)$")
    if not rest then return nil end
    local authority, path = rest:match("^([^/]+)(/.*)$")
    if not authority then
        authority = rest
        path = "/"
    end
    local host, port_s = authority:match("^([^:]+):(%d+)$")
    if not host then
        host = authority
        port_s = "80"
    end
    local port = tonumber(port_s) or 80
    if host == "" then return nil end
    return host, port, path or "/"
end

local function sock_wait_readable(sock, events, timeout_ms)
    local okp, nready, evs = pcall(nixio.poll, { { fd = sock, events = events } }, timeout_ms)
    if not okp then return false end
    if type(evs) == "table" then
        for _, ev in ipairs(evs) do
            if ev.fd == sock and (ev.revents or 0) > 0 then return true end
        end
    end
    return (tonumber(nready) or 0) > 0
end

http_json_request = function(method, url, token, body_obj, timeout_ms)
    local host, port, path = parse_http_url(url)
    if not host then return nil, "invalid_url" end
    local ok_s, sock = pcall(nixio.socket, "inet", "stream")
    if not ok_s or not sock then return nil, "socket_failed" end
    pcall(function() sock:setblocking(false) end)
    local okc, cr1, cr2 = pcall(function() return sock:connect(host, port) end)
    local connected_now = okc and (cr1 == true or cr1 == 1 or cr1 == 0 or cr1 == 150 or cr1 == "150")
    local in_progress = okc and (cr2 == 150 or cr2 == "150" or cr2 == "EINPROGRESS" or cr2 == true)
    if not (connected_now or in_progress) then
        pcall(function() sock:close() end)
        return nil, "connect_failed"
    end
    local pf = nixio.poll_flags
    local fout, fin = pf("out"), pf("in")
    local deadline = mono_ms() + (timeout_ms or 1000)
    if not sock_wait_readable(sock, fout, math.max(1, deadline - mono_ms())) then
        pcall(function() sock:close() end)
        return nil, "connect_timeout"
    end
    local body_text = body_obj and json_encode(body_obj) or nil
    local host_hdr = host
    if port ~= 80 then host_hdr = host .. ":" .. tostring(port) end
    local req = tostring(method or "GET") .. " " .. path .. " HTTP/1.1\r\n" ..
        "Host: " .. host_hdr .. "\r\n" ..
        "Accept: application/json\r\n" ..
        "User-Agent: opmanager-lite/" .. VERSION .. "\r\n" ..
        "Connection: close\r\n"
    if token and token ~= "" then
        req = req .. "X-Agent-Token: " .. token .. "\r\n"
    end
    if body_text then
        req = req .. "Content-Type: application/json; charset=utf-8\r\n" ..
            "Content-Length: " .. tostring(#body_text) .. "\r\n"
    end
    req = req .. "\r\n" .. (body_text or "")
    local sent = 1
    local guard = 0
    while sent <= #req and guard < 200 do
        guard = guard + 1
        local ok, n, err = pcall(function() return sock:send(req:sub(sent, sent + 4095)) end)
        if ok and n and n > 0 then
            sent = sent + n
        elseif ok and (err == "EAGAIN" or err == "EWOULDBLOCK") then
            if not sock_wait_readable(sock, fout, math.max(1, deadline - mono_ms())) then
                pcall(function() sock:close() end)
                return nil, "send_timeout"
            end
        else
            pcall(function() sock:close() end)
            return nil, "send_failed"
        end
    end
    local raw = ""
    local content_length = nil
    local header_end = nil
    while mono_ms() < deadline do
        if not sock_wait_readable(sock, fin, math.max(1, deadline - mono_ms())) then break end
        local ok, chunk = pcall(function() return sock:recv(8192) end)
        if not ok or not chunk or chunk == "" then break end
        raw = raw .. chunk
        if #raw > 524288 then break end
        if not header_end then
            local sep = raw:find("\r\n\r\n", 1, true)
            local sep_len = 4
            if not sep then
                sep = raw:find("\n\n", 1, true)
                sep_len = 2
            end
            if sep then
                header_end = sep + sep_len - 1
                local head = raw:sub(1, sep - 1):lower()
                local cl = head:match("content%-length:%s*(%d+)")
                content_length = tonumber(cl)
            end
        end
        if header_end and content_length and (#raw - header_end) >= content_length then
            break
        end
    end
    pcall(function() sock:close() end)
    if raw == "" then return nil, "empty_response" end
    local sep = raw:find("\r\n\r\n", 1, true)
    local sep_len = 4
    if not sep then
        sep = raw:find("\n\n", 1, true)
        sep_len = 2
    end
    if not sep then return nil, "bad_response" end
    local head = raw:sub(1, sep - 1)
    local code = tonumber(head:match("^HTTP/%d%.%d%s+(%d+)")) or 0
    local body = raw:sub(sep + sep_len)
    if code == 0 then return nil, "bad_status" end
    if body == "" then return code, {} end
    local okp, obj = pcall(jsonc.parse, body)
    if okp and type(obj) == "table" then return code, obj end
    return code, nil
end

-- ---------------------------------------------------------------------------
-- Configuration (UCI file parser)
-- ---------------------------------------------------------------------------
local function parse_uci_file(path)
    local order, secs = {}, {}
    local cur = nil
    local anon_counts = {}
    local data = read_file(path)
    for line in (data .. "\n"):gmatch("([^\n]*)\n") do
        line = line:gsub("\r$", "")
        local t = trim(line)
        if t ~= "" and t:sub(1, 1) ~= "#" then
            local ctype, rest = t:match("^config%s+(%S+)%s*(.*)$")
            if ctype then
                local name = rest:match("^'([^']*)'") or rest:match('^"([^"]*)"') or rest:match("^(%S+)")
                if not name or name == "" then
                    local c = anon_counts[ctype] or 0
                    name = "@" .. ctype .. "[" .. c .. "]"
                    anon_counts[ctype] = c + 1
                end
                cur = { name = name, type = ctype, opts = {}, lists = {} }
                secs[name] = cur
                order[#order + 1] = cur
            else
                local k, v = t:match("^option%s+(%S+)%s+(.+)$")
                if k and cur then
                    v = v:gsub("^'(.*)'$", "%1"):gsub('^"(.*)"$', "%1")
                    cur.opts[k] = v
                else
                    local lk, lv = t:match("^list%s+(%S+)%s+(.+)$")
                    if lk and cur then
                        lv = lv:gsub("^'(.*)'$", "%1"):gsub('^"(.*)"$', "%1")
                        cur.lists[lk] = cur.lists[lk] or {}
                        table.insert(cur.lists[lk], lv)
                    end
                end
            end
        end
    end
    return order, secs
end

local parse_firewall_whitelist

local function load_cfg()
    local order, secs = parse_uci_file(CFG_PATH)
    local main = secs["main"]
    if not main then
        for _, s in ipairs(order) do main = s; break end
    end
    local cfg = { enabled = true, listen = "0.0.0.0:8898", token = "", allow_write = true,
        manager_url = "",
        firewall_auto = true, firewall_whitelist = "", whitelist = arr({}) }
    if main then
        local o = main.opts
        if o.enabled ~= nil then cfg.enabled = bool_from(o.enabled) end
        if o.listen and trim(o.listen) ~= "" then cfg.listen = trim(o.listen) end
        cfg.token = trim(o.token or "")
        cfg.manager_url = trim(o.manager_url or ""):gsub("/+$", "")
        if o.allow_write ~= nil then cfg.allow_write = bool_from(o.allow_write) end
        if o.firewall_auto ~= nil then cfg.firewall_auto = bool_from(o.firewall_auto) end
        local wl_parts = {}
        if o.firewall_whitelist and trim(o.firewall_whitelist) ~= "" then
            wl_parts[#wl_parts + 1] = trim(o.firewall_whitelist)
        end
        if main.lists and main.lists.firewall_whitelist then
            for _, v in ipairs(main.lists.firewall_whitelist) do
                if trim(v) ~= "" then wl_parts[#wl_parts + 1] = trim(v) end
            end
        end
        cfg.firewall_whitelist = table.concat(wl_parts, ",")
    end
    cfg.whitelist = parse_firewall_whitelist(cfg.firewall_whitelist)
    return cfg
end

local function valid_ipv4(s)
    local a, b, c, d = tostring(s or ""):match("^(%d+)%.(%d+)%.(%d+)%.(%d+)$")
    if not a then return false end
    for _, v in ipairs({ a, b, c, d }) do
        local n = tonumber(v)
        if not n or n < 0 or n > 255 then return false end
    end
    return true
end

parse_firewall_whitelist = function(raw)
    local out = arr({})
    local seen = {}
    for token in tostring(raw or ""):gsub(";", ","):gmatch("[^,%s]+") do
        if token == "*" or token == "0.0.0.0/0" then return arr({}) end
        local norm = nil
        local ip, prefix = token:match("^(%d+%.%d+%.%d+%.%d+)/(%d+)$")
        if ip then
            local p = tonumber(prefix)
            if valid_ipv4(ip) and p and p >= 0 and p <= 32 then
                if p == 0 then return arr({}) end
                norm = ip .. "/" .. tostring(p)
            end
        elseif valid_ipv4(token) then
            norm = token .. "/32"
        end
        if norm and not seen[norm] then
            seen[norm] = true
            out[#out + 1] = norm
        end
    end
    return out
end

local function ipv4_to_num(ip)
    local a, b, c, d = tostring(ip or ""):match("^(%d+)%.(%d+)%.(%d+)%.(%d+)$")
    if not a then return nil end
    local nums = { tonumber(a), tonumber(b), tonumber(c), tonumber(d) }
    for _, n in ipairs(nums) do if not n or n < 0 or n > 255 then return nil end end
    return ((nums[1] * 256 + nums[2]) * 256 + nums[3]) * 256 + nums[4]
end

local function ip_in_cidr(ip, cidr)
    local base, prefix = tostring(cidr or ""):match("^(.-)/(%d+)$")
    if not base then return tostring(ip) == tostring(cidr) end
    local ipn, basen = ipv4_to_num(ip), ipv4_to_num(base)
    if not ipn or not basen then return false end
    local p = tonumber(prefix)
    if not p or p < 0 or p > 32 then return false end
    local factor = 2 ^ (32 - p)
    return math.floor(ipn / factor) == math.floor(basen / factor)
end

local function source_allowed(cfg, remote)
    if not cfg or not cfg.whitelist or #cfg.whitelist == 0 then return true end
    remote = trim(remote or "")
    if remote == "127.0.0.1" or remote == "::1" or remote == "::ffff:127.0.0.1" then return true end
    if remote:sub(1, 7) == "::ffff:" then remote = remote:sub(8) end
    for _, cidr in ipairs(cfg.whitelist) do
        if ip_in_cidr(remote, cidr) then return true end
    end
    return false
end

local LITE_FW_PREFIX = "openwrt-manager-lite-"
local LITE_FW_SEC_PREFIX = "openwrt_manager_lite_rule_"

local function parse_fw_uci_show(data)
    local secs = {}
    for line in tostring(data or ""):gmatch("[^\n]+") do
        local lhs, rhs = line:match("^([^=]+)=(.*)$")
        if lhs then
            local rest = lhs:match("^firewall%.(.+)$")
            if rest then
                local dot = rest:find(".", 1, true)
                local sec, opt
                if dot then
                    sec = rest:sub(1, dot - 1)
                    opt = rest:sub(dot + 1)
                else
                    sec = rest
                    opt = "__type"
                end
                if sec ~= "" then
                    secs[sec] = secs[sec] or {}
                    local v = trim(rhs)
                    v = v:gsub("^'(.*)'$", "%1"):gsub('^"(.*)"$', "%1")
                    secs[sec][opt] = v
                end
            end
        end
    end
    return secs
end

local function is_managed_fw_section(sec, opts)
    if sec:match("^" .. LITE_FW_SEC_PREFIX .. "%d+$") then return true end
    local name = trim((opts and opts.name) or "")
    return name:sub(1, #LITE_FW_PREFIX) == LITE_FW_PREFIX
end

local function desired_fw_rules(cfg)
    local port = tonumber((cfg.listen or ""):match(":(%d+)$")) or PORT
    local rules = {}
    if not cfg.firewall_auto then return rules, tostring(port) end
    local base = LITE_FW_PREFIX .. tostring(port)
    if #cfg.whitelist == 0 then
        rules[1] = { name = base, src_ip = "" }
        return rules, tostring(port)
    end
    for idx, cidr in ipairs(cfg.whitelist) do
        local name = base
        if idx > 1 then name = base .. "-" .. tostring(idx) end
        rules[#rules + 1] = { name = name, src_ip = cidr }
    end
    return rules, tostring(port)
end

local function fw_rules_match(secs, desired, port)
    local managed = 0
    local by_name = {}
    for sec, opts in pairs(secs) do
        if is_managed_fw_section(sec, opts) then
            managed = managed + 1
            by_name[trim(opts.name or "")] = opts
        end
    end
    if managed ~= #desired then return false end
    for _, spec in ipairs(desired) do
        local o = by_name[spec.name]
        if not o then return false end
        if trim(o.src or "") ~= "wan" or trim(o.proto or "") ~= "tcp"
            or trim(o.dest_port or "") ~= tostring(port) or trim(o.target or "") ~= "ACCEPT"
            or trim(o.family or "") ~= "ipv4" then
            return false
        end
        if trim(o.src_ip or "") ~= spec.src_ip then return false end
    end
    return true
end

local function ensure_firewall(cfg)
    if not file_exists("/etc/config/firewall") then
        if cfg.firewall_auto then log_line("WARN firewall config not found") end
        return false
    end
    local out = sh("uci -q show firewall")
    if trim(out) == "" then
        if cfg.firewall_auto then log_line("WARN uci show firewall empty") end
        return false
    end
    local secs = parse_fw_uci_show(out)
    local desired, port = desired_fw_rules(cfg)
    if fw_rules_match(secs, desired, port) then return true end

    local anon_idx, named = {}, {}
    for sec, opts in pairs(secs) do
        if is_managed_fw_section(sec, opts) then
            local idx = sec:match("^@rule%[(%d+)%]$")
            if idx then anon_idx[#anon_idx + 1] = tonumber(idx) else named[#named + 1] = sec end
        end
    end
    table.sort(anon_idx, function(a, b) return a > b end)
    for _, idx in ipairs(anon_idx) do
        run_cmd("uci -q delete " .. sh_quote("firewall.@rule[" .. tostring(idx) .. "]"))
    end
    for _, sec in ipairs(named) do
        run_cmd("uci -q delete " .. sh_quote("firewall." .. sec))
    end
    for i = 0, 7 do
        run_cmd("uci -q delete " .. sh_quote("firewall." .. LITE_FW_SEC_PREFIX .. tostring(i)))
    end

    for idx, spec in ipairs(desired) do
        local sec = LITE_FW_SEC_PREFIX .. tostring(idx - 1)
        local function setopt(k, v)
            run_cmd("uci -q set " .. sh_quote("firewall." .. sec .. "." .. k .. "=" .. tostring(v)))
        end
        run_cmd("uci -q set " .. sh_quote("firewall." .. sec .. "=rule"))
        setopt("name", spec.name)
        setopt("family", "ipv4")
        setopt("src", "wan")
        setopt("proto", "tcp")
        setopt("dest_port", port)
        setopt("target", "ACCEPT")
        if spec.src_ip ~= "" then setopt("src_ip", spec.src_ip) end
    end
    run_cmd("uci -q commit firewall")
    if file_exists("/etc/init.d/firewall") then
        os.execute("/etc/init.d/firewall reload >/dev/null 2>&1")
    end
    if cfg.firewall_auto then
        log_line("INFO firewall allow tcp " .. tostring(port) .. " whitelist=" .. table.concat(cfg.whitelist, ","))
    else
        log_line("INFO firewall managed rules removed")
    end
    return true
end

-- ---------------------------------------------------------------------------
-- Resource collection helpers
-- ---------------------------------------------------------------------------
local function ubus_call(obj, method, args)
    local ok, conn = pcall(ubus.connect)
    if not ok or not conn then return nil end
    local ok2, res = pcall(function() return conn:call(obj, method, args or {}) end)
    if ok2 then return res end
    return nil
end

local function parse_release()
    local rel = {}
    for line in (read_file("/etc/openwrt_release") .. "\n"):gmatch("([^\n]*)\n") do
        local k, v = line:match("^([%w_]+)=(.+)$")
        if k then
            v = trim(v)
            if v:sub(1, 1) == "'" then v = v:sub(2) end
            if v:sub(-1) == "'" then v = v:sub(1, -2) end
            rel[k] = trim(v:gsub("\r", ""):gsub("'$", ""))
        end
    end
    return rel
end

local function get_iface_dump()
    local map = {}
    local dump = ubus_call("network.interface", "dump", {})
    if dump and type(dump.interface) == "table" then
        for _, it in ipairs(dump.interface) do
            if type(it) == "table" and it.interface then map[tostring(it.interface)] = it end
        end
    end
    return map
end

local function parse_iface(it)
    local out = { up = false, proto = "", ip = "", mask = 0, gateway = "", dns = arr({}), device = "", uptime = 0 }
    if type(it) ~= "table" then return out end
    out.up = it.up == true
    out.proto = trim(it.proto)
    out.device = first_nonempty(it.l3_device, it.device)
    out.uptime = tonumber(it.uptime) or 0
    if type(it["ipv4-address"]) == "table" and it["ipv4-address"][1] then
        out.ip = trim(it["ipv4-address"][1].address)
        out.mask = tonumber(it["ipv4-address"][1].mask) or 0
    end
    if type(it.route) == "table" then
        for _, r in ipairs(it.route) do
            if type(r) == "table" and tostring(r.target) == "0.0.0.0" and tonumber(r.mask) == 0 then
                out.gateway = trim(r.nexthop)
                break
            end
        end
    end
    if type(it["dns-server"]) == "table" then
        for _, d in ipairs(it["dns-server"]) do out.dns[#out.dns + 1] = tostring(d) end
    end
    return out
end

local function get_br_lan_info(ifaces)
    local lan = parse_iface(ifaces["lan"])
    local ip, mask = lan.ip, lan.mask
    if ip == "" then
        local out = sh("ip -4 addr show dev br-lan 2>/dev/null")
        ip, mask = out:match("inet%s+(%d+%.%d+%.%d+%.%d+)/(%d+)")
        mask = tonumber(mask) or 24
    end
    local mac = trim(read_file("/sys/class/net/br-lan/address")):upper()
    local br_assign = trim(read_file("/sys/class/net/br-lan/addr_assign_type"))
    local eth0_assign = trim(read_file("/sys/class/net/eth0/addr_assign_type"))
    if mac == "" or br_assign == "1" or eth0_assign == "1" then
        for _, ifn in ipairs({ "eth1", "ra0", "rax0" }) do
            local a = trim(read_file("/sys/class/net/" .. ifn .. "/addr_assign_type"))
            local m = trim(read_file("/sys/class/net/" .. ifn .. "/address")):upper()
            if m ~= "" and a == "0" then mac = m; break end
        end
    end
    local cidr = ""
    if ip ~= "" then cidr = ip .. "/" .. tostring(mask > 0 and mask or 24) end
    return { ip = ip, mask = mask > 0 and mask or 24, mac = mac, cidr = cidr, iface = lan }
end

local function parse_cpu_times()
    local lines = {}
    for line in (read_file("/proc/stat") .. "\n"):gmatch("([^\n]*)\n") do
        if line:match("^cpu%d*%s+") then
            local name = line:match("^(cpu%d*)")
            local nums = {}
            for v in line:gmatch("%d+") do nums[#nums + 1] = tonumber(v) or 0 end
            local total, idle = 0, 0
            for i = 1, 8 do total = total + (nums[i] or 0) end
            idle = (nums[4] or 0) + (nums[5] or 0)
            lines[name] = { total = total, idle = idle }
        end
    end
    return lines
end

local function collect_cpu()
    local a = parse_cpu_times()
    nixio.nanosleep(0, 150000000)
    local b = parse_cpu_times()
    local function pct(name)
        local x, y = a[name], b[name]
        if not x or not y then return 0 end
        local dt = y.total - x.total
        local di = y.idle - x.idle
        if dt <= 0 then return 0 end
        local p = 100 * (dt - di) / dt
        if p < 0 then p = 0 elseif p > 100 then p = 100 end
        return round1(p)
    end
    local per_core = arr({})
    local i = 0
    while b["cpu" .. i] do
        per_core[#per_core + 1] = pct("cpu" .. i)
        i = i + 1
    end
    return pct("cpu"), per_core
end

local function parse_meminfo()
    local m = {}
    for line in (read_file("/proc/meminfo") .. "\n"):gmatch("([^\n]*)\n") do
        local k, v = line:match("^(%w+):%s*(%d+)")
        if k then m[k] = tonumber(v) or 0 end
    end
    return m
end

local function collect_system()
    local m = parse_meminfo()
    local total = m.MemTotal or 0
    local free = m.MemFree or 0
    local buffers = m.Buffers or 0
    local cached = m.Cached or 0
    local available = m.MemAvailable or (free + buffers + cached)
    local used = total - available
    if used < 0 then used = 0 end
    local mem = {
        total = total, used = used, available = available, free = free,
        buffers = buffers, cached = cached,
        swap_total = m.SwapTotal or 0, swap_free = m.SwapFree or 0,
        usage_pct = total > 0 and round1(used / total * 100) or 0,
    }
    local sv = nixio.fs.statvfs and nixio.fs.statvfs("/") or nil
    local storage = { mount = "/", total = 0, used = 0, available = 0, usage_pct = 0 }
    if sv then
        local bsize = sv.bsize or 4096
        local total_b = (sv.blocks or 0) * bsize
        local free_b = (sv.bfree or 0) * bsize
        local avail_b = (sv.bavail or 0) * bsize
        local used_b = total_b - free_b
        storage.total = total_b
        storage.available = avail_b
        storage.used = used_b
        storage.usage_pct = total_b > 0 and round1(used_b / total_b * 100) or 0
    end
    local ct_count = read_int("/proc/sys/net/netfilter/nf_conntrack_count", -1)
    if ct_count < 0 then
        ct_count = 0
        for line in (read_file("/proc/net/nf_conntrack") .. "\n"):gmatch("([^\n]+)") do
            if trim(line) ~= "" then ct_count = ct_count + 1 end
        end
    end
    local ct_max = read_int("/proc/sys/net/netfilter/nf_conntrack_max", 0)
    local sock = { tcp_inuse = 0, tcp_tw = 0, udp_inuse = 0 }
    for line in (read_file("/proc/net/sockstat") .. "\n"):gmatch("([^\n]*)\n") do
        if line:match("^TCP:") then
            sock.tcp_inuse = tonumber(line:match("inuse%s+(%d+)")) or 0
            sock.tcp_tw = tonumber(line:match("tw%s+(%d+)")) or 0
        elseif line:match("^UDP:") then
            sock.udp_inuse = tonumber(line:match("inuse%s+(%d+)")) or 0
        end
    end
    local loads = {}
    for v in (read_file("/proc/loadavg") .. " "):gmatch("([%d%.]+)") do
        if #loads < 3 then loads[#loads + 1] = tonumber(v) or 0 end
    end
    local cpu_pct, per_core = collect_cpu()
    return {
        load = arr(loads),
        cpu_usage_pct = cpu_pct,
        cpu_per_core_pct = per_core,
        memory = mem,
        storage = storage,
        conntrack = { count = ct_count, max = ct_max, usage_pct = ct_max > 0 and round1(ct_count / ct_max * 100) or 0 },
        sockstat = sock,
    }
end

local function package_installed(pkg)
    if file_exists("/usr/lib/opkg/info/" .. pkg .. ".control") or file_exists("/usr/lib/opkg/info/" .. pkg .. ".list") then
        return true
    end
    local status = read_file("/usr/lib/opkg/status")
    if status:find("Package: " .. pkg .. "\n", 1, true) then return true end
    local apk = read_file("/lib/apk/db/installed")
    if apk:find("P:" .. pkg .. "\n", 1, true) then return true end
    return false
end

local function collect_features(net_order, net_secs)
    local fw_order, fw_secs = parse_uci_file("/etc/config/firewall")
    local fw_def = nil
    for _, s in ipairs(fw_order) do if s.type == "defaults" then fw_def = s; break end end
    local turbo = nil
    local t_order, t_secs = parse_uci_file("/etc/config/turboacc")
    for _, s in ipairs(t_order) do if s.type == "turboacc" then turbo = s; break end end
    local hw_order, hw_secs = parse_uci_file("/etc/config/hwacc")
    local hwnat = false
    for _, s in ipairs(hw_order) do
        if s.type == "hwnat" and bool_from(s.opts.enabled) then hwnat = true end
    end

    local usb_supported = package_installed("kmod-usb-net-rndis") or file_exists("/sys/class/net/usb0")
    local flow_supported = file_exists("/sys/module/nf_flow_table") or package_installed("kmod-nf-flow") or hwnat
    local flow_enabled = false
    local flow_hw = false
    local fastpath = ""
    if fw_def then
        local fo = fw_def.opts.flow_offloading
        local foh = fw_def.opts.flow_offloading_hw
        if fo ~= nil or foh ~= nil then flow_supported = true end
        flow_enabled = bool_from(fo) or bool_from(foh)
        flow_hw = bool_from(foh)
    end
    if turbo then
        local fp = tostring(turbo.opts.fastpath or "")
        local setv = turbo.opts.set
        if fp ~= "" then flow_supported = true end
        if fp == "flow_offloading" then
            if setv == "0" then flow_enabled = false
            elseif not fw_def or (not fw_def.opts.flow_offloading and not fw_def.opts.flow_offloading_hw) then flow_enabled = true end
            if bool_from(turbo.opts.fastpath_fo_hw) then flow_hw = true end
        elseif fp ~= "" and fp ~= "disabled" and fp ~= "flow_offloading" then
            fastpath = fp
            if not fw_def or (not fw_def.opts.flow_offloading and not fw_def.opts.flow_offloading_hw) then
                flow_enabled = setv ~= "0"
            end
        end
    end
    if hwnat and not flow_enabled and fastpath == "" then
        flow_supported = true
        flow_enabled = true
        fastpath = "mediatek_hnat"
    end
    if fastpath == "" then
        if flow_enabled then fastpath = flow_hw and "flow_offloading_hw" or "flow_offloading"
        elseif file_exists("/sys/module/mtkhnat") then fastpath = "mediatek_hnat" end
    end

    local fullcone_mode = 0
    if fw_def and fw_def.opts.fullcone and trim(fw_def.opts.fullcone) ~= "" then
        fullcone_mode = tonumber(trim(fw_def.opts.fullcone)) or 0
    elseif turbo and turbo.opts.fullcone and trim(turbo.opts.fullcone) ~= "" then
        fullcone_mode = tonumber(trim(turbo.opts.fullcone)) or 0
    end
    local fullcone_supported = fullcone_mode > 0 or package_installed("kmod-ipt-fullconenat")
        or package_installed("iptables-mod-fullconenat") or file_exists("/sys/module/xt_FULLCONENAT")
    local fullcone_name = ""
    if fullcone_mode == 2 then fullcone_name = "Boardcom Fullcone"
    elseif fullcone_mode == 1 then fullcone_name = "xt_FULLCONENAT" end

    local cc = trim(read_file("/proc/sys/net/ipv4/tcp_congestion_control")):lower()
    local avail_raw = trim(read_file("/proc/sys/net/ipv4/tcp_available_congestion_control"))
    local seen, avail = {}, arr({})
    for item in avail_raw:gmatch("%S+") do
        item = item:lower()
        if not seen[item] then seen[item] = true; avail[#avail + 1] = item end
    end
    if #avail == 0 and cc ~= "" then avail[#avail + 1] = cc; seen[cc] = true end
    table.sort(avail)

    return {
        usb_wan_supported = usb_supported,
        flow_offloading_supported = flow_supported,
        flow_offloading_enabled = flow_enabled,
        flow_offloading_hw = flow_hw,
        fastpath_engine = fastpath,
        fullcone_supported = fullcone_supported,
        fullcone_mode = fullcone_mode,
        fullcone_name = fullcone_name,
        tcp_congestion_control = cc,
        tcp_available = avail,
        reno_supported = seen["reno"] == true or cc == "reno",
    }, hw_order, hw_secs
end

local function find_usb_wan_section(net_order, net_secs)
    for _, s in ipairs(net_order) do
        if s.type == "interface" then
            local low = s.name:lower()
            if low == "usb_wan" or (low:find("usb", 1, true) and low:find("wan", 1, true)) then return s end
        end
    end
    for _, s in ipairs(net_order) do
        if s.type == "interface" then
            local dev = (s.opts.device or s.opts.ifname or ""):lower()
            if dev:match("^usb%d+$") then return s end
        end
    end
    return nil
end

local function collect_usb_wan(net_order, net_secs)
    local supported = package_installed("kmod-usb-net-rndis") or file_exists("/sys/class/net/usb0")
    local info = {
        supported = supported, configured = false, section = "USB_WAN",
        ifname = "usb0", proto = "dhcp", mode = "dhcp", auto = true,
        present = false, link = "absent", driver = "",
    }
    local sec = find_usb_wan_section(net_order, net_secs)
    if sec then
        info.section = sec.name
        info.configured = true
        local dev = first_nonempty(sec.opts.device, sec.opts.ifname, "usb0")
        info.ifname = dev:match("^(%S+)") or dev
        info.proto = (trim(sec.opts.proto):lower())
        if info.proto == "" then info.proto = "dhcp" end
        if info.proto == "dhcp" then info.mode = "dhcp"
        elseif info.proto == "static" then info.mode = "static"
        elseif info.proto == "pppoe" then info.mode = "pppoe"
        elseif info.proto == "none" then info.mode = "ap"
        else info.mode = info.proto end
        local av = sec.opts.auto
        info.auto = av == nil or bool_from(av)
    end
    local base = "/sys/class/net/" .. info.ifname
    if file_exists(base .. "/operstate") or file_exists(base .. "/address") then
        info.present = true
        local carrier = trim(read_file(base .. "/carrier")) == "1"
        local oper = trim(read_file(base .. "/operstate")):lower()
        info.link = (carrier or oper == "up") and "up" or "down"
        local uevent = read_file(base .. "/device/uevent")
        info.driver = trim(uevent:match("DRIVER=([^\n]+)") or "")
    end
    return info
end

local function collect_wan(ifaces)
    local it = ifaces["wan"]
    local x = parse_iface(it)
    local wan = {
        interface = "wan",
        status = x.up and "up" or "down",
        internet = x.up and x.ip ~= "" and x.gateway ~= "",
        proto = x.proto,
        ip = x.ip,
        gateway = x.gateway,
        dns = x.dns,
        device = x.device,
        uptime_sec = x.uptime,
    }
    if x.note then wan.note = x.note end
    return wan
end

-- ---------------------------------------------------------------------------
-- Network config endpoint
-- ---------------------------------------------------------------------------
local function find_interface_section(order, name)
    for _, s in ipairs(order) do
        if s.type == "interface" and s.name == name then return s end
    end
    return nil
end

local function find_dhcp_section(order, iface)
    for _, s in ipairs(order) do
        if s.type == "dhcp" and (s.name == iface or s.opts.interface == iface) then return s end
    end
    return nil
end

local function ip_to_uint(ip)
    local a, b, c, d = tostring(ip):match("^(%d+)%.(%d+)%.(%d+)%.(%d+)$")
    if not a then return nil end
    a, b, c, d = tonumber(a), tonumber(b), tonumber(c), tonumber(d)
    if a > 255 or b > 255 or c > 255 or d > 255 then return nil end
    return ((a * 256 + b) * 256 + c) * 256 + d
end

local function uint_to_ip(n)
    local d = n % 256; n = math.floor(n / 256)
    local c = n % 256; n = math.floor(n / 256)
    local b = n % 256; n = math.floor(n / 256)
    local a = n % 256
    return string.format("%d.%d.%d.%d", a, b, c, d)
end

local function netmask_bits(mask)
    local n = tonumber(mask)
    if n then return n end
    local u = ip_to_uint(mask)
    if not u then return nil end
    local bits = 0
    local bit = 2147483648
    while bit >= 1 and math.floor(u / bit) % 2 == 1 do
        bits = bits + 1
        bit = bit / 2
    end
    return bits
end

local function collect_network()
    local net_order, net_secs = parse_uci_file("/etc/config/network")
    local dhcp_order, dhcp_secs = parse_uci_file("/etc/config/dhcp")
    local features = collect_features(net_order, net_secs)
    local usb = collect_usb_wan(net_order, net_secs)

    local wan = { section = "wan", ifname = "", proto = "", mode = "", auto = true, username = "", has_password = false, ipaddr = "", netmask = "", gateway = "", dns = arr({}) }
    local wsec = find_interface_section(net_order, "wan") or find_interface_section(net_order, "WAN")
    if wsec then
        local o = wsec.opts
        wan.section = wsec.name
        wan.ifname = first_nonempty(o.ifname, o.device)
        wan.proto = trim(o.proto):lower()
        if wan.proto == "pppoe" then wan.mode = "pppoe"
        elseif wan.proto == "dhcp" then wan.mode = "dhcp"
        elseif wan.proto == "static" then wan.mode = "static"
        elseif wan.proto == "none" then wan.mode = "ap"
        else wan.mode = wan.proto end
        wan.auto = o.auto == nil or bool_from(o.auto)
        wan.username = o.username or ""
        wan.has_password = trim(o.password or "") ~= ""
        wan.ipaddr = o.ipaddr or ""
        wan.netmask = o.netmask or ""
        wan.gateway = o.gateway or ""
        for d in tostring(o.dns or ""):gmatch("%S+") do wan.dns[#wan.dns + 1] = d end
    else
        wan.proto = "none"; wan.mode = "ap"
    end

    if usb.configured and usb.auto and not wan.auto then
        local usec = find_interface_section(net_order, usb.section)
        local eff = {
            section = usb.section, ifname = usb.ifname, proto = usb.proto, mode = "usb_wan",
            auto = true, username = "", has_password = false,
            ipaddr = usec and (usec.opts.ipaddr or "") or "",
            netmask = usec and (usec.opts.netmask or "") or "",
            gateway = usec and (usec.opts.gateway or "") or "",
            dns = arr({}),
        }
        wan = eff
    end

    local lan_sec = find_interface_section(net_order, "lan")
    local lan = { section = "lan", ifname = "", ipaddr = "192.168.1.1", netmask = "255.255.255.0",
        dhcp_available = false, dhcp_enabled = false, dhcp_start = 100, dhcp_limit = 150,
        dhcp_start_ip = "", dhcp_end_ip = "", leasetime = "" }
    if lan_sec then
        local o = lan_sec.opts
        lan.section = lan_sec.name
        lan.ifname = first_nonempty(o.ifname, o.device)
        lan.ipaddr = first_nonempty(o.ipaddr, "192.168.1.1")
        lan.netmask = first_nonempty(o.netmask, "255.255.255.0")
    end
    local dsec = find_dhcp_section(dhcp_order, "lan")
    if dsec then
        local o = dsec.opts
        lan.dhcp_available = true
        local ign = tostring(o.ignore or ""):lower()
        lan.dhcp_enabled = not (ign == "1" or ign == "true" or ign == "yes" or ign == "on")
        lan.dhcp_start = tonumber(o.start) or 100
        lan.dhcp_limit = tonumber(o.limit) or 150
        if lan.dhcp_start <= 0 then lan.dhcp_start = 100 end
        if lan.dhcp_limit <= 0 then lan.dhcp_limit = 150 end
        lan.leasetime = o.leasetime or ""
        local ip_u = ip_to_uint(lan.ipaddr)
        local ip_m = ip_to_uint(lan.netmask)
        if ip_u and ip_m then
            local base = ip_u - (ip_u % (4294967296 - ip_m))
            lan.dhcp_start_ip = uint_to_ip(base + lan.dhcp_start)
            lan.dhcp_end_ip = uint_to_ip(base + lan.dhcp_start + lan.dhcp_limit - 1)
        end
    end

    local dns = { section = "", servers = arr({}) }
    for _, s in ipairs(dhcp_order) do
        if s.type == "dnsmasq" then
            dns.section = s.name
            for item in tostring(s.opts.server or ""):gmatch("%S+") do dns.servers[#dns.servers + 1] = item end
            break
        end
    end
    return { ok = true, wan = wan, usb_wan = usb, lan = lan, dns = dns, features = features }
end

-- ---------------------------------------------------------------------------
-- Proc net dev / ports / wifi / clients
-- ---------------------------------------------------------------------------
local function parse_proc_net_dev()
    local out = {}
    for line in (read_file("/proc/net/dev") .. "\n"):gmatch("([^\n]*)\n") do
        local name, rest = line:match("^%s*([%w%._%-]+):%s*(.+)$")
        if name and rest then
            local n = {}
            for v in rest:gmatch("%d+") do n[#n + 1] = tonumber(v) or 0 end
            out[name] = {
                rx_bytes = n[1] or 0, rx_packets = n[2] or 0, rx_errs = n[3] or 0, rx_drop = n[4] or 0,
                tx_bytes = n[9] or 0, tx_packets = n[10] or 0, tx_errs = n[11] or 0, tx_drop = n[12] or 0,
            }
        end
    end
    return out
end

local function load_port_rates(cur)
    os.execute("mkdir -p " .. STATE_DIR)
    local state_path = STATE_DIR .. "/ports.state"
    local prev = {}
    for line in (read_file(state_path) .. "\n"):gmatch("([^\n]*)\n") do
        local name, rx, tx, ts = line:match("^(%S+)%s+(%d+)%s+(%d+)%s+(%d+)")
        if name then prev[name] = { rx = tonumber(rx), tx = tonumber(tx), ts = tonumber(ts) } end
    end
    local now = os.time()
    local rates = {}
    local save = {}
    for name, c in pairs(cur) do
        local p = prev[name]
        local rxr, txr = 0, 0
        if p and now > p.ts and c.rx_bytes >= p.rx and c.tx_bytes >= p.tx then
            local dt = now - p.ts
            rxr = math.floor((c.rx_bytes - p.rx) * 8 / dt)
            txr = math.floor((c.tx_bytes - p.tx) * 8 / dt)
        end
        rates[name] = { rx = rxr, tx = txr }
        save[#save + 1] = string.format("%s %d %d %d", name, c.rx_bytes, c.tx_bytes, now)
    end
    write_file(state_path, table.concat(save, "\n") .. "\n")
    return rates
end

local function read_link(ifname)
    local base = "/sys/class/net/" .. ifname
    if not file_exists(base .. "/address") then return nil end
    local carrier_raw = trim(read_file(base .. "/carrier"))
    local oper = trim(read_file(base .. "/operstate")):lower()
    local carrier = carrier_raw == "1" or oper == "up"
    local speed = tonumber(trim(read_file(base .. "/speed")))
    if speed and speed <= 0 then speed = nil end
    local duplex = trim(read_file(base .. "/duplex"))
    local mac = trim(read_file(base .. "/address")):upper()
    return { carrier = carrier, speed = speed, duplex = duplex, mac = mac, oper = oper }
end

local function parse_iwinfo_info(out)
    local info = {}
    info.ssid = out:match('ESSID:%s*"([^"]*)"') or ""
    local ch, ghz = out:match("Channel:%s*(%d+)%s*%(([%d%.]+)%s*GHz%)")
    info.channel = ch or ""
    info.freq = ghz and tonumber(ghz) or nil
    info.txpower = tonumber(out:match("Tx%-Power:%s*(-?%d+)%s*dBm") or "")
    info.bitrate = tonumber(out:match("Bit Rate:%s*([%d%.]+)%s*MBit/s") or "")
    info.encryption = trim(out:match("Encryption:%s*([^\n]+)") or "")
    info.ap = out:match("Access Point:%s*([%xX:]+)") or ""
    info.mode = out:match("Mode:%s*(%S+)") or ""
    return info
end

local function parse_iwinfo_assoclist(out)
    local list = {}
    local cur = nil
    for line in (out .. "\n"):gmatch("([^\n]*)\n") do
        local mac, sig = line:match("^%s*(%x%x:%x%x:%x%x:%x%x:%x%x:%x%x)%s+(-?%d+)%s*dBm")
        if mac then
            cur = { mac = mac:upper(), rssi = tonumber(sig) or nil, rx = 0, tx = 0 }
            list[#list + 1] = cur
        elseif cur then
            local rx = line:match("RX:%s*([%d%.]+)%s*MBit/s")
            local tx = line:match("TX:%s*([%d%.]+)%s*MBit/s")
            if rx then cur.rx = tonumber(rx) or 0 end
            if tx then cur.tx = tonumber(tx) or 0 end
        end
    end
    return list
end

local function band_from_hwmode(hw)
    hw = tostring(hw or "")
    if hw:match("^11a") or hw == "11ac" or hw == "11ad" then return "5G" end
    return "2.4G"
end

local function collect_wifi()
    local w_order, w_secs = parse_uci_file("/etc/config/wireless")
    local list = arr({})
    local stations = {} -- ifname -> list
    for _, radio in ipairs(w_order) do
        if radio.type == "wifi-device" then
            local band = band_from_hwmode(radio.opts.hwmode)
            local iface = nil
            for _, s in ipairs(w_order) do
                if s.type == "wifi-iface" and s.opts.device == radio.name then
                    if not iface or s.opts.mode == nil or s.opts.mode == "" or s.opts.mode == "ap" then
                        iface = s
                        if s.opts.mode == "ap" then break end
                    end
                end
            end
            local ifname = iface and trim(iface.opts.ifname or "") or ""
            if ifname == "" then
                ifname = (band == "5G") and "rax0" or "ra0"
            end
            local disabled = (radio.opts.disabled == "1") or (iface and iface.opts.disabled == "1")
            local iout = ifname ~= "" and sh("iwinfo " .. sh_quote(ifname) .. " info 2>/dev/null") or ""
            local iw = parse_iwinfo_info(iout)
            local assoc = ifname ~= "" and parse_iwinfo_assoclist(sh("iwinfo " .. sh_quote(ifname) .. " assoclist 2>/dev/null")) or {}
            stations[ifname] = assoc
            local ssid = trim((iface and iface.opts.ssid) or "")
            if ssid == "" and iw.ssid ~= "" and iw.ssid ~= "unknown" then ssid = iw.ssid end
            local security = trim((iface and iface.opts.encryption) or "")
            if security == "" and iw.encryption ~= "" and iw.encryption ~= "unknown" then security = iw.encryption end
            local channel = iw.channel ~= "" and iw.channel or trim(radio.opts.channel or "")
            if channel == "" then channel = "auto" end
            local w = {
                band = band,
                device = radio.name,
                ifname = ifname,
                ssid = ssid,
                enabled = not disabled,
                channel = channel,
                width = trim(radio.opts.htmode or ""),
                security = security,
                clients = #assoc,
                mode = "ap",
            }
            if iw.txpower then w.txpower_dbm = iw.txpower end
            if iw.bitrate then w.bitrate_mbps = iw.bitrate end
            list[#list + 1] = w
        end
    end
    return list, stations, w_order, w_secs
end

local function ip_in_lan(ip, lan_ip, mask)
    local a = ip_to_uint(ip); local b = ip_to_uint(lan_ip)
    if not a or not b then return false end
    local bits = netmask_bits(mask) or 24
    if bits <= 0 then return false end
    if bits >= 24 then
        return math.floor(a / 256) == math.floor(b / 256)
    end
    local net = 4294967296 - math.pow(2, 32 - bits)
    local base = b - (b % net)
    return a >= base and a < base + net
end

local function collect_clients(lan, stations, wifi_list)
    local leases = {}
    for line in (read_file("/tmp/dhcp.leases") .. "\n"):gmatch("([^\n]*)\n") do
        local exp, mac, ip, name, cid = line:match("^(%S+)%s+(%S+)%s+(%S+)%s+(%S+)%s+(%S+)")
        if mac then
            mac = mac:upper()
            leases[mac] = { ip = ip, name = (name ~= "*" and name or ""), cid = cid }
        end
    end
    local arp = {}
    for line in (read_file("/proc/net/arp") .. "\n"):gmatch("([^\n]*)\n") do
        local ip, hwtype, flags, mac, mask, dev = line:match("^(%S+)%s+(%S+)%s+(%S+)%s+(%S+)%s+(%S+)%s+(%S+)")
        if ip and ip ~= "IP" and mac ~= "00:00:00:00:00:00" and dev and (dev:match("^br%-") or dev:match("^lan")) then
            arp[mac:upper()] = { ip = ip, dev = dev, complete = flags == "0x2" }
        end
    end
    local mac_to_wifi = {}
    local wifi_conn = {}
    for _, w in ipairs(wifi_list) do
        wifi_conn[w.ifname] = w.band .. " Wi-Fi"
    end
    for ifname, assoc in pairs(stations) do
        for _, st in ipairs(assoc) do
            mac_to_wifi[st.mac] = { ifname = ifname, rssi = st.rssi, rx = st.rx, tx = st.tx }
        end
    end
    local map = {}
    local function ensure(mac)
        if not map[mac] then
            map[mac] = {
                name = "", mac = mac, ip = "", connection = "有线", rssi_dbm = null(),
                tx_rate_mbps = 0, rx_rate_mbps = 0, online = true, wired = true,
                ifname = "", rx_bytes = 0, tx_bytes = 0, bound = false,
            }
        end
        return map[mac]
    end
    for mac, l in pairs(leases) do
        if ip_in_lan(l.ip, lan.ip, lan.mask) then
            local c = ensure(mac)
            c.ip = l.ip; c.name = l.name; c.connection = "有线"; c.wired = true; c.ifname = "br-lan"
        end
    end
    for mac, a in pairs(arp) do
        if a.complete and ip_in_lan(a.ip, lan.ip, lan.mask) then
            local c = ensure(mac)
            if c.ip == "" then c.ip = a.ip end
            if c.connection == "有线" then c.ifname = a.dev end
        end
    end
    for mac, w in pairs(mac_to_wifi) do
        local c = ensure(mac)
        c.connection = wifi_conn[w.ifname] or "Wi-Fi"
        c.wired = false
        c.ifname = w.ifname
        if w.rssi then c.rssi_dbm = w.rssi end
        c.tx_rate_mbps = w.tx or 0
        c.rx_rate_mbps = w.rx or 0
        if arp[mac] then c.ip = arp[mac].ip end
        if c.ip == "" and leases[mac] then c.ip = leases[mac].ip end
    end
    local list = {}
    for _, c in pairs(map) do list[#list + 1] = c end
    table.sort(list, function(a, b)
        local ai, bi = ip_to_uint(a.ip), ip_to_uint(b.ip)
        if ai and bi then return ai < bi end
        if ai then return true end
        if bi then return false end
        return a.mac < b.mac
    end)
    return arr(list)
end

local function parse_board_switch_roles(dev_name)
    local roles = {}
    local ok, board = pcall(jsonc.parse, read_file("/etc/board.json"))
    if not ok or type(board) ~= "table" then return roles end
    local switches = board["switch"]
    if type(switches) ~= "table" then return roles end
    local sw = switches[dev_name]
    if type(sw) ~= "table" then
        for _, v in pairs(switches) do
            if type(v) == "table" and type(v.ports) == "table" then sw = v; break end
        end
    end
    if type(sw) ~= "table" or type(sw.ports) ~= "table" then return roles end
    local lan_no = 0
    for _, p in ipairs(sw.ports) do
        if type(p) == "table" and p.num ~= nil then
            local num = tonumber(p.num)
            if num then
                local role = trim(tostring(p.role or "")):lower()
                if role == "lan" then
                    local idx = tonumber(p.index)
                    if idx and idx > 0 then lan_no = idx else lan_no = lan_no + 1 end
                    roles[num] = { kind = "lan", label = "LAN" .. tostring(lan_no) }
                elseif role == "wan" then
                    roles[num] = { kind = "wan", label = "WAN" }
                elseif p.device ~= nil and trim(tostring(p.device)) ~= "" then
                    roles[num] = false
                end
            end
        end
    end
    return roles
end

local function parse_swconfig_show(out)
    local states = {}
    local cur = nil
    for line in (out .. "\n"):gmatch("([^\n]*)\n") do
        local t = trim(line)
        local pn = t:match("^Port%s+(%d+):$")
        if pn then
            cur = { port = tonumber(pn), up = false, speed = nil, duplex = "", rx = 0, tx = 0 }
            states[cur.port] = cur
        elseif cur then
            local lk = t:match("link:%s*port:%d+%s+link:(%a+)") or t:match("^link:%s*(%a+)")
            if lk then
                cur.up = (lk == "up")
                cur.speed = tonumber(t:match("speed:(%d+)"))
                if t:find("full-duplex", 1, true) then cur.duplex = "full"
                elseif t:find("half-duplex", 1, true) then cur.duplex = "half" end
            end
            local rx = t:match("^RxGoodByte%s*:%s*(%d+)") or t:match("^RxByte%s*:%s*(%d+)")
            if rx then cur.rx = tonumber(rx) or 0 end
            local tx = t:match("^TxByte%s*:%s*(%d+)")
            if tx then cur.tx = tonumber(tx) or 0 end
        end
    end
    return states
end

-- 采集 swconfig 交换机物理口（如 K2P MT7530：LAN1-LAN4 / WAN），CPU 口不展示。
local function collect_swconfig_ports()
    local result = {}
    for line in (sh("swconfig list") .. "\n"):gmatch("([^\n]*)\n") do
        local dev = trim(line):match("^Found:%s+(%S+)")
        if dev and dev ~= "" then
            local show = sh("swconfig dev " .. sh_quote(dev) .. " show")
            local states = parse_swconfig_show(show)
            local roles = parse_board_switch_roles(dev)
            local nums = {}
            for num in pairs(states) do nums[#nums + 1] = num end
            table.sort(nums)
            local lan_no = 0
            for _, num in ipairs(nums) do
                local role = roles[num]
                if role ~= false then
                    local kind, label
                    if role then
                        kind, label = role.kind, role.label
                    else
                        lan_no = lan_no + 1
                        kind, label = "lan", "LAN" .. tostring(lan_no)
                    end
                    local st = states[num]
                    result[#result + 1] = {
                        name = dev .. "." .. tostring(num),
                        label = label,
                        kind = kind,
                        up = st.up,
                        speed = st.speed,
                        duplex = st.duplex or "",
                        rx = st.rx or 0,
                        tx = st.tx or 0,
                    }
                end
            end
        end
    end
    return result
end

local function collect_ports(ifaces, wan, lan_info, wifi_list)
    local cur = parse_proc_net_dev()
    local sw_ports = collect_swconfig_ports()
    for _, sp in ipairs(sw_ports) do
        cur[sp.name] = {
            rx_bytes = sp.rx, tx_bytes = sp.tx,
            rx_packets = 0, tx_packets = 0, rx_errs = 0, tx_errs = 0,
        }
    end
    local rates = load_port_rates(cur)
    local list = arr({})
    local seen = {}
    local function add(name, label, kind)
        if seen[name] or not cur[name] then return end
        seen[name] = true
        local link = read_link(name)
        local stats = cur[name]
        local rt = rates[name] or { rx = 0, tx = 0 }
        local ipv4 = ""
        if name == wan.device then ipv4 = wan.ip end
        if name == "br-lan" or (lan_info.iface and name == lan_info.iface.device) then ipv4 = lan_info.ip end
        local p = {
            name = name, label = label, kind = kind,
            link = (link and link.carrier) and "up" or "down",
            carrier = link and link.carrier or false,
            duplex = link and link.duplex or "",
            mac = link and link.mac or "",
            ipv4 = ipv4,
            rx_bytes = stats.rx_bytes, tx_bytes = stats.tx_bytes,
            rx_packets = stats.rx_packets, tx_packets = stats.tx_packets,
            rx_errs = stats.rx_errs, tx_errs = stats.tx_errs,
            rx_rate_bps = rt.rx, tx_rate_bps = rt.tx,
        }
        if link and link.speed then p.speed_mbps = link.speed end
        list[#list + 1] = p
    end
    add(wan.device ~= "" and wan.device or "eth1", "WAN", "wan")
    add("br-lan", "LAN", "bridge")
    add("eth0", "CPU 内部口", "cpu")
    for _, w in ipairs(wifi_list) do
        local speed = w.bitrate_mbps and math.floor(w.bitrate_mbps + 0.5) or nil
        if w.ifname ~= "" and cur[w.ifname] and not seen[w.ifname] then
            seen[w.ifname] = true
            local stats = cur[w.ifname]
            local rt = rates[w.ifname] or { rx = 0, tx = 0 }
            local link = read_link(w.ifname)
            local p = {
                name = w.ifname, label = w.band .. " Wi-Fi", kind = "wifi",
                link = (w.enabled and link and link.carrier) and "up" or (w.enabled and "up" or "down"),
                carrier = w.enabled and true or false,
                duplex = "", mac = link and link.mac or "", ipv4 = "",
                rx_bytes = stats.rx_bytes, tx_bytes = stats.tx_bytes,
                rx_packets = stats.rx_packets, tx_packets = stats.tx_packets,
                rx_errs = stats.rx_errs, tx_errs = stats.tx_errs,
                rx_rate_bps = rt.rx, tx_rate_bps = rt.tx,
            }
            if speed and speed > 0 then p.speed_mbps = speed; p.wireless_rate_mbps = speed end
            list[#list + 1] = p
        end
    end
    add("usb0", "USB_WAN", "usb_wan")

    local has_base_wan = false
    for _, p in ipairs(list) do
        if p.kind == "wan" then has_base_wan = true; break end
    end
    for _, sp in ipairs(sw_ports) do
        if not seen[sp.name] and not (has_base_wan and sp.kind == "wan") then
            seen[sp.name] = true
            local rt = rates[sp.name] or { rx = 0, tx = 0 }
            local p = {
                name = sp.name, label = sp.label, kind = sp.kind,
                link = sp.up and "up" or "down",
                carrier = sp.up,
                duplex = sp.duplex or "",
                mac = "", ipv4 = "",
                rx_bytes = sp.rx or 0, tx_bytes = sp.tx or 0,
                rx_packets = 0, tx_packets = 0, rx_errs = 0, tx_errs = 0,
                rx_rate_bps = rt.rx, tx_rate_bps = rt.tx,
            }
            if sp.speed and sp.speed > 0 then p.speed_mbps = sp.speed end
            list[#list + 1] = p
        end
    end
    return list
end

local function collect_device(ifaces, lan_info)
    local board = ubus_call("system", "board", {}) or {}
    local rel = parse_release()
    local brel = board.release or {}
    local hostname = first_nonempty(board.hostname, read_file("/proc/sys/kernel/hostname"))
    local model = first_nonempty(board.model, read_file("/proc/device-tree/model"))
    local compat = trim(read_file("/proc/device-tree/compatible"))
    local board_name = first_nonempty(board.board_name, compat)
    local sys_cpu = trim(board.system or "")
    local soc = sys_cpu:gsub("%s+ver:.*$", "")
    if soc == "" then soc = first_nonempty(compat:match("([^,]+,[^,]+)")) end
    local cpuinfo = read_file("/proc/cpuinfo")
    local cpu_model = first_nonempty(cpuinfo:match("cpu model%s*:%s*([^\n]+)"), sys_cpu)
    local cores = 0
    for _ in cpuinfo:gmatch("processor%s*:") do cores = cores + 1 end
    if cores < 1 then cores = 1 end
    local kernel = first_nonempty(read_file("/proc/sys/kernel/osrelease"), board.kernel)
    local distro_id = first_nonempty(rel.DISTRIB_ID, brel.distribution, "OpenWrt")
    local distro_ver = first_nonempty(rel.DISTRIB_RELEASE, brel.version)
    local revision = first_nonempty(rel.DISTRIB_REVISION, brel.revision)
    local desc = first_nonempty(rel.DISTRIB_DESCRIPTION, brel.description, distro_id)
    local distro = trim(distro_id .. " " .. distro_ver)
    local firmware = desc
    if distro_ver ~= "" and not firmware:find(distro_ver, 1, true) then
        firmware = trim(firmware .. " · " .. distro)
    end
    if revision ~= "" and not firmware:find(revision, 1, true) then
        firmware = trim(firmware .. " " .. revision)
    end
    local arch = first_nonempty(rel.DISTRIB_ARCH, brel.target)
    local uptime = tonumber((read_file("/proc/uptime"):match("^(%S+)"))) or 0
    return {
        hostname = hostname,
        model = model,
        board = board_name,
        soc = soc,
        cpu_model = cpu_model,
        cpu_cores = cores,
        firmware = firmware,
        distro = distro,
        revision = revision,
        kernel = kernel,
        arch = arch,
        uptime_sec = math.floor(uptime),
        lan_ip = lan_info.ip,
        mac = lan_info.mac,
    }
end

-- ---------------------------------------------------------------------------
-- Traffic statistics (/tmp/opm-lite/traffic.json) + backup to NAS manager
-- ---------------------------------------------------------------------------
local traffic_state_path = STATE_DIR .. "/traffic.json"
local traffic_max_bytes = 300000
local traffic_state = nil
local traffic_flows = {}
local traffic_flows_init = false
local traffic_last_save = 0
local traffic_last_push = 0
local traffic_last_push_fail_log = 0
local traffic_restore_attempted = false

local function traffic_count(map)
    local n = 0
    for _ in pairs(map or {}) do n = n + 1 end
    return n
end

local function traffic_week_start(now_ts)
    local t = os.date("*t", now_ts or os.time())
    local wday = t.wday or 2
    local days = (wday + 5) % 7
    if days < 0 then days = days + 7 end
    local day_start = os.time({ year = t.year, month = t.month, day = t.day, hour = 0, min = 0, sec = 0 })
    return day_start - days * 86400
end

local function traffic_normalize_clients(raw)
    local out = {}
    if type(raw) == "table" then
        for mac, item in pairs(raw) do
            if type(item) == "table" then
                local key = trim(tostring(mac)):upper()
                if key ~= "" then
                    out[key] = {
                        rx_bytes = math.floor(tonumber(item.rx_bytes) or 0),
                        tx_bytes = math.floor(tonumber(item.tx_bytes) or 0),
                        last_seen = math.floor(tonumber(item.last_seen) or 0),
                    }
                end
            end
        end
    end
    return out
end

local function traffic_ensure_week(state, now_ts)
    local ws = traffic_week_start(now_ts)
    if not state.clients or type(state.clients) ~= "table" then state.clients = {} end
    if not state.week_start or state.week_start == 0 then
        state.week_start = ws
        return false
    end
    if state.week_start ~= ws then
        state.week_start = ws
        state.clients = {}
        traffic_flows = {}
        traffic_flows_init = false
        return true
    end
    return false
end

local function traffic_encode_state(state)
    return json_encode({
        version = 1,
        week_start = state.week_start or 0,
        updated_at = state.updated_at or 0,
        clients = state.clients or {},
    })
end

local function traffic_prune_and_encode(state, now_ts)
    state.version = 1
    state.updated_at = now_ts or os.time()
    local data = traffic_encode_state(state)
    local guard = 0
    while #data > traffic_max_bytes and guard < 1000 do
        guard = guard + 1
        local items = {}
        for mac, c in pairs(state.clients or {}) do
            items[#items + 1] = {
                mac = mac,
                seen = tonumber(c.last_seen) or 0,
                total = (tonumber(c.rx_bytes) or 0) + (tonumber(c.tx_bytes) or 0),
            }
        end
        if #items == 0 then break end
        table.sort(items, function(a, b)
            if a.seen ~= b.seen then return a.seen < b.seen end
            if a.total ~= b.total then return a.total < b.total end
            return a.mac < b.mac
        end)
        local remove = math.floor(#items / 10)
        if remove < 1 then remove = 1 end
        for i = 1, remove do
            if items[i] then state.clients[items[i].mac] = nil end
        end
        data = traffic_encode_state(state)
    end
    return data
end

local function traffic_save(force)
    if not traffic_state then return nil end
    local now = os.time()
    traffic_ensure_week(traffic_state, now)
    if not force and (now - traffic_last_save) < 3 then return nil end
    local data = traffic_prune_and_encode(traffic_state, now)
    os.execute("mkdir -p " .. sh_quote(STATE_DIR))
    local tmp = traffic_state_path .. ".tmp"
    if not write_file(tmp, data) then return nil end
    local ok = os.rename(tmp, traffic_state_path)
    if not ok then
        os.remove(tmp)
        return nil
    end
    traffic_last_save = now
    return #data
end

local function traffic_identity()
    local node = bridge_node() or {}
    return {
        id = tostring(node.id or ""),
        lan_mac = tostring(node.lan_mac or ""):upper(),
        lan_ip = tostring(node.lan_ip or ""),
        hostname = tostring(node.hostname or ""),
    }
end

local function traffic_fetch_manager_backup(cfg)
    local base = trim(cfg.manager_url or "")
    if base == "" or not cfg.token or cfg.token == "" then return nil end
    local node = traffic_identity()
    local query = "/api/plugin/traffic-backup?bridge_id=" .. tostring(node.id or "") ..
        "&lan_mac=" .. tostring(node.lan_mac or "")
    local code, obj = http_json_request("GET", base .. query, cfg.token, nil, 1500)
    if code == 200 and type(obj) == "table" and obj.ok == true and obj.found == true
        and type(obj.traffic) == "table" then
        local tr = obj.traffic
        return {
            version = 1,
            week_start = tonumber(tr.week_start) or 0,
            updated_at = tonumber(tr.updated_at) or 0,
            clients = traffic_normalize_clients(tr.clients),
        }
    end
    return nil
end

local function traffic_load(cfg)
    if traffic_state then
        traffic_ensure_week(traffic_state, os.time())
        return traffic_state
    end
    local state = nil
    if file_exists(traffic_state_path) then
        local okp, obj = pcall(jsonc.parse, read_file(traffic_state_path))
        if okp and type(obj) == "table" then
            state = {
                version = 1,
                week_start = tonumber(obj.week_start) or 0,
                updated_at = tonumber(obj.updated_at) or 0,
                clients = traffic_normalize_clients(obj.clients),
            }
        end
    end
    local restored = false
    if not state and cfg and cfg.manager_url and cfg.manager_url ~= "" and not traffic_restore_attempted then
        traffic_restore_attempted = true
        state = traffic_fetch_manager_backup(cfg)
        if state then
            restored = true
            log_line("INFO traffic state restored from manager clients=" .. tostring(traffic_count(state.clients)))
        end
    end
    if not state then
        state = { version = 1, week_start = 0, updated_at = 0, clients = {} }
    end
    traffic_state = state
    traffic_ensure_week(traffic_state, os.time())
    if restored then traffic_save(true) end
    return traffic_state
end

local function traffic_push_manager(cfg, force, timeout_ms)
    if not cfg or not cfg.manager_url or cfg.manager_url == "" or not cfg.token or cfg.token == "" then
        return false
    end
    if not traffic_state then return false end
    local now = os.time()
    if not force and (now - traffic_last_push) < 30 then return false end
    traffic_last_push = now
    local node = traffic_identity()
    local payload = {
        identity = { id = node.id, lan_mac = node.lan_mac, lan_ip = node.lan_ip },
        traffic = {
            version = 1,
            week_start = traffic_state.week_start or 0,
            updated_at = traffic_state.updated_at or now,
            clients = traffic_state.clients or {},
        },
    }
    local base = trim(cfg.manager_url or "")
    local code, obj = http_json_request("POST", base .. "/api/plugin/traffic-backup",
        cfg.token, payload, timeout_ms or 900)
    if code == 200 and type(obj) == "table" and obj.ok == true then
        return true
    end
    if now - traffic_last_push_fail_log >= 300 then
        traffic_last_push_fail_log = now
        log_line("WARN traffic backup push failed: " .. tostring(obj or code or "no response"))
    end
    return false
end

local function parse_conntrack_line(line)
    local fields = {}
    for f in line:gmatch("%S+") do fields[#fields + 1] = f end
    if #fields < 10 then return nil end
    if fields[1] ~= "ipv4" then return nil end
    local proto = fields[3]
    if proto ~= "tcp" and proto ~= "udp" and proto ~= "icmp" then return nil end
    local section = 0
    local orig_src, orig_dst, orig_sport, orig_dport = "", "", "", ""
    local orig_bytes, reply_bytes = 0, 0
    for _, f in ipairs(fields) do
        if f:sub(1, 4) == "src=" then
            section = section + 1
            if section == 1 then orig_src = f:sub(5) end
        elseif f:sub(1, 4) == "dst=" then
            if section == 1 then orig_dst = f:sub(5) end
        elseif f:sub(1, 6) == "sport=" then
            if section == 1 then orig_sport = f:sub(7) end
        elseif f:sub(1, 6) == "dport=" then
            if section == 1 then orig_dport = f:sub(7) end
        elseif f:sub(1, 6) == "bytes=" then
            local v = tonumber(f:sub(7)) or 0
            if section <= 1 then orig_bytes = v else reply_bytes = v end
        end
    end
    if orig_src == "" or orig_dst == "" then return nil end
    return {
        key = proto .. "|" .. orig_src .. "|" .. orig_sport .. "|" .. orig_dst .. "|" .. orig_dport,
        orig_src = orig_src,
        orig_dst = orig_dst,
        orig_bytes = orig_bytes,
        reply_bytes = reply_bytes,
    }
end

local function ignored_traffic_peer(ip)
    local a, b, c, d = tostring(ip or ""):match("^(%d+)%.(%d+)%.(%d+)%.(%d+)$")
    if not a then return true end
    a, b, c, d = tonumber(a), tonumber(b), tonumber(c), tonumber(d)
    if not a or not b or not c or not d then return true end
    if a < 0 or a > 255 or b < 0 or b > 255 or c < 0 or c > 255 or d < 0 or d > 255 then return true end
    if a == 0 or a == 127 or (a >= 224 and a <= 239) then return true end
    if d == 0 or d == 255 then return true end
    return false
end

local function traffic_add_entry(state, mac, rx, tx, now_ts)
    local entry = state.clients[mac]
    if not entry then
        entry = { rx_bytes = 0, tx_bytes = 0, last_seen = 0 }
        state.clients[mac] = entry
    end
    entry.rx_bytes = math.floor((tonumber(entry.rx_bytes) or 0) + (rx or 0))
    entry.tx_bytes = math.floor((tonumber(entry.tx_bytes) or 0) + (tx or 0))
    entry.last_seen = now_ts
end

local function update_client_traffic(cfg, lan_info, clients, force_save)
    local state = traffic_load(cfg)
    local now = os.time()
    traffic_ensure_week(state, now)
    local lan_ip = trim((lan_info or {}).ip or "")
    local ip_to_mac = {}
    for _, c in ipairs(clients or {}) do
        local ip = trim(c.ip or "")
        local mac = trim(c.mac or ""):upper()
        if ip ~= "" and mac ~= "" then ip_to_mac[ip] = mac end
    end
    local current = {}
    local raw = read_file("/proc/net/nf_conntrack")
    if raw ~= "" then
        for line in (raw .. "\n"):gmatch("([^\n]*)\n") do
            local tline = trim(line)
            if tline ~= "" then
                local flow = parse_conntrack_line(tline)
                if flow and flow.orig_src ~= lan_ip and flow.orig_dst ~= lan_ip
                    and not ignored_traffic_peer(flow.orig_dst) then
                    local mac_src = ip_to_mac[flow.orig_src]
                    local mac_dst = ip_to_mac[flow.orig_dst]
                    if mac_src or mac_dst then
                        current[flow.key] = { orig = flow.orig_bytes, reply = flow.reply_bytes }
                        if traffic_flows_init then
                            local prev = traffic_flows[flow.key]
                            local d_orig, d_reply
                            if prev and flow.orig_bytes >= prev.orig then
                                d_orig = flow.orig_bytes - prev.orig
                            else
                                d_orig = flow.orig_bytes
                            end
                            if prev and flow.reply_bytes >= prev.reply then
                                d_reply = flow.reply_bytes - prev.reply
                            else
                                d_reply = flow.reply_bytes
                            end
                            if mac_src then
                                traffic_add_entry(state, mac_src, d_reply, d_orig, now)
                            end
                            if mac_dst then
                                traffic_add_entry(state, mac_dst, d_orig, d_reply, now)
                            end
                        end
                    end
                end
            end
        end
    end
    traffic_flows = current
    traffic_flows_init = true
    for _, c in ipairs(clients or {}) do
        local mac = trim(c.mac or ""):upper()
        if mac ~= "" then
            local entry = state.clients[mac]
            if not entry then
                entry = { rx_bytes = 0, tx_bytes = 0, last_seen = now }
                state.clients[mac] = entry
            end
            c.rx_bytes = tonumber(entry.rx_bytes) or 0
            c.tx_bytes = tonumber(entry.tx_bytes) or 0
        end
    end
    traffic_save(force_save and true or false)
    if cfg and cfg.manager_url and cfg.manager_url ~= "" then
        traffic_push_manager(cfg, false, 800)
    end
    return state
end

local function traffic_payload()
    local state = traffic_state
    if not state then
        state = traffic_load(load_cfg())
    end
    local now = os.time()
    traffic_ensure_week(state, now)
    traffic_save(true)
    local data = read_file(traffic_state_path)
    local tz = os.date("%z") or ""
    if #tz == 5 then tz = tz:sub(1, 3) .. ":" .. tz:sub(4, 5) end
    if tz == "" then tz = "+08:00" end
    return {
        ok = true,
        file = traffic_state_path,
        file_bytes = #data,
        max_bytes = traffic_max_bytes,
        week_start = state.week_start or 0,
        updated_at = state.updated_at or 0,
        now = now,
        server_tz = tz,
        clients = state.clients or {},
    }
end

-- ---------------------------------------------------------------------------
-- Installed packages list (opkg / apk database, no shell needed)
-- ---------------------------------------------------------------------------
local function parse_opkg_status_text(text)
    local out = {}
    local seen = {}
    local cur = {}
    local function flush()
        local name = trim(cur.name or "")
        local status = (cur.status or ""):lower()
        if name ~= "" and not seen[name] and (status == "" or status:find("installed", 1, true)) then
            seen[name] = true
            local desc = trim(cur.desc or "")
            if #desc > 200 then desc = desc:sub(1, 200) end
            out[#out + 1] = {
                name = name,
                version = trim(cur.version or ""),
                arch = trim(cur.arch or ""),
                description = desc,
            }
        end
        cur = {}
    end
    for line in (text .. "\n"):gmatch("([^\n]*)\n") do
        line = line:gsub("\r$", "")
        if trim(line) == "" then
            flush()
        else
            local k, v = line:match("^([%w%-_]+):%s*(.*)$")
            if k == "Package" then cur.name = v
            elseif k == "Version" then cur.version = v
            elseif k == "Architecture" then cur.arch = v
            elseif k == "Status" then cur.status = v
            elseif k == "Description" and not cur.desc then cur.desc = v
            end
        end
    end
    flush()
    return out
end

local function parse_apk_installed_text(text)
    local out = {}
    local seen = {}
    local cur = {}
    local function flush()
        local name = trim(cur.P or "")
        if name ~= "" and not seen[name] then
            seen[name] = true
            local desc = trim(cur.T or "")
            if #desc > 200 then desc = desc:sub(1, 200) end
            out[#out + 1] = {
                name = name,
                version = trim(cur.V or ""),
                arch = trim(cur.A or ""),
                description = desc,
            }
        end
        cur = {}
    end
    for line in (text .. "\n"):gmatch("([^\n]*)\n") do
        line = line:gsub("\r$", "")
        if trim(line) == "" then
            flush()
        else
            local k, v = line:match("^([A-Z]):(.*)$")
            if k then cur[k] = v end
        end
    end
    flush()
    return out
end

local function collect_packages()
    local manager = ""
    local items = {}
    if file_exists("/usr/lib/opkg/status") then
        manager = "opkg"
        items = parse_opkg_status_text(read_file("/usr/lib/opkg/status"))
    elseif file_exists("/usr/bin/opkg") or file_exists("/bin/opkg") then
        manager = "opkg"
        for line in (sh("opkg list-installed") .. "\n"):gmatch("([^\n]*)\n") do
            local name, version = line:match("^(%S+)%s+%-%s+(.+)$")
            if name then
                items[#items + 1] = { name = name, version = trim(version), arch = "", description = "" }
            end
        end
    elseif file_exists("/lib/apk/db/installed") then
        manager = "apk"
        items = parse_apk_installed_text(read_file("/lib/apk/db/installed"))
    elseif file_exists("/sbin/apk") or file_exists("/usr/bin/apk") then
        manager = "apk"
        for line in (sh("apk list --installed") .. "\n"):gmatch("([^\n]*)\n") do
            local token, arch, desc = line:match("^(%S+)%s+(%S+)%s+(.+)$")
            if token and token ~= "WARNING" then
                local name, ver = token:match("^(.+)%-([%d][^%-]*)$")
                if not name then name, ver = token, "" end
                items[#items + 1] = { name = name, version = ver or "", arch = arch or "", description = trim(desc or "") }
            end
        end
    end
    if manager == "" then
        return nil, "未在路由器上找到 opkg 或 apk 包管理器"
    end
    table.sort(items, function(a, b) return tostring(a.name) < tostring(b.name) end)
    return { ok = true, manager = manager, count = #items, packages = arr(items) }, nil
end

local function remove_package(raw_name)
    local name = trim(tostring(raw_name or ""))
    if name == "" then
        return nil, "missing_name", "缺少应用包名"
    end
    if not name:match("^[%w][%w%+%._%-]*$") or #name > 128 then
        return nil, "invalid_name", "应用包名不合法（仅允许字母、数字、+._-）"
    end
    local manager, bin = "", ""
    if file_exists("/usr/bin/opkg") then
        manager, bin = "opkg", "/usr/bin/opkg"
    elseif file_exists("/bin/opkg") then
        manager, bin = "opkg", "/bin/opkg"
    elseif file_exists("/sbin/apk") then
        manager, bin = "apk", "/sbin/apk"
    elseif file_exists("/usr/bin/apk") then
        manager, bin = "apk", "/usr/bin/apk"
    end
    if manager == "" then
        return nil, "no_package_manager", "未在路由器上找到 opkg 或 apk 包管理器"
    end
    local cmd = (manager == "opkg" and (bin .. " remove " .. sh_quote(name)) or (bin .. " del " .. sh_quote(name)))
    local t0 = os.time()
    local p = io.popen(cmd .. " 2>&1")
    if not p then
        return nil, "remove_failed", "无法执行卸载命令"
    end
    local out = p:read("*a") or ""
    local ok = p:close()
    local took = (os.time() - t0) * 1000
    if not (ok == true or ok == 0) then
        return nil, "remove_failed", "卸载应用失败: " .. trim(out):sub(1, 500)
    end
    return {
        ok = true,
        removed = true,
        package = name,
        manager = manager,
        output = trim(out):sub(1, 4000),
        took_ms = took,
    }, nil, nil
end

local function collect_snapshot()
    local cfg = load_cfg()
    local ifaces = get_iface_dump()
    local lan_info = get_br_lan_info(ifaces)
    local device = collect_device(ifaces, lan_info)
    local system = collect_system()
    local wan = collect_wan(ifaces)
    local net_order, net_secs = parse_uci_file("/etc/config/network")
    local usb = collect_usb_wan(net_order, net_secs)
    local features = collect_features(net_order, net_secs)
    local wifi, stations = collect_wifi()
    local clients = collect_clients(lan_info, stations, wifi)
    update_client_traffic(cfg, lan_info, clients, false)
    local ports = collect_ports(ifaces, wan, lan_info, wifi)
    local hw_order, hw_secs = parse_uci_file("/etc/config/hwacc")
    local hnat_enabled = false
    for _, s in ipairs(hw_order) do if s.type == "hwnat" and bool_from(s.opts.enabled) then hnat_enabled = true end end
    local online = 0
    for _, c in ipairs(clients) do if c.online ~= false then online = online + 1 end end
    return {
        ok = true,
        collected_at = os.date("!%Y-%m-%dT%H:%M:%SZ"),
        agent = { version = VERSION, listen = "0.0.0.0:" .. tostring(PORT), allow_write = cfg.allow_write,
            uptime_sec = system_uptime(), firewall_auto = cfg.firewall_auto, firewall_whitelist = cfg.whitelist },
        device = device,
        system = system,
        wan = wan,
        usb_wan = usb,
        features = features,
        hnat = { supported = false, enabled = hnat_enabled, ppe_count = 0, ppe = arr({}), note = "lite 版未采集 PPE 统计" },
        ports = ports,
        wifi = wifi,
        clients = clients,
        mesh = {
            supported = false,
            standard = "OpenWrt / QWRT 单机（lite）",
            controller = {
                id = "ctrl-" .. first_nonempty(lan_info.mac, device.hostname),
                name = first_nonempty(device.hostname, device.model, "OpenWrt"),
                model = trim(device.model),
                ip = lan_info.ip,
                status = "online",
                backhaul = "本地",
                clients = online,
                uptime_sec = device.uptime_sec,
            },
            agents = arr({}),
        },
    }
end

function system_uptime()
    return math.floor(tonumber(read_file("/proc/uptime"):match("^(%S+)")) or 0)
end

-- ---------------------------------------------------------------------------
-- Bridge node & peers scanning
-- ---------------------------------------------------------------------------
bridge_node = function()
    local ifaces = get_iface_dump()
    local lan_info = get_br_lan_info(ifaces)
    local device = collect_device(ifaces, lan_info)
    local id = (lan_info.mac:gsub(":", ""))
    if id == "" then id = first_nonempty(device.hostname, lan_info.ip) end
    return {
        id = id,
        name = first_nonempty(device.hostname, device.model, lan_info.ip, "OpenWrt"),
        hostname = device.hostname,
        model = device.model,
        soc = device.soc,
        arch = device.arch,
        firmware = device.firmware,
        lan_ip = lan_info.ip,
        lan_mac = lan_info.mac,
        lan_cidr = lan_info.cidr,
        base_url = "",
        agent_version = VERSION,
    }
end

local function http_get_identity(ip, token)
    -- blocking single probe with nonblocking connect/poll is done in batches below
end

local function scan_bridge_peers(token)
    local tsec, tusec = nixio.gettimeofday()
    local started_ms = (tsec or os.time()) * 1000 + math.floor((tusec or 0) / 1000)
    local self = bridge_node()
    local info = { subnet = self.lan_cidr, candidates = 0, reachable = 0, authorized = 0, unauthorized = 0, duration_ms = 0 }
    local ip_u = ip_to_uint(self.lan_ip)
    if not ip_u or self.lan_ip == "" then
        info.error = "未找到 LAN IPv4 地址，无法扫描局域网"
        return arr({}), info
    end
    local bits = netmask_bits(self.lan_cidr:match("/(%d+)$") or 24) or 24
    local scan_bits = bits < 24 and 24 or bits
    local a, b, c, d = self.lan_ip:match("^(%d+)%.(%d+)%.(%d+)%.(%d+)$")
    local base = ((tonumber(a) * 256 + tonumber(b)) * 256 + tonumber(c)) * 256
    local host_count = 2 ^ (32 - scan_bits)
    local candidates = {}
    local seen_ip = {}
    if host_count <= 256 then
        local start_ip = base
        local end_ip = base + host_count - 1
        local self_u = ip_to_uint(self.lan_ip)
        for n = start_ip + 1, end_ip - 1 do
            if n ~= self_u then candidates[#candidates + 1] = uint_to_ip(n) end
        end
    else
        local start_ip = base
        for n = start_ip + 1, start_ip + 254 do
            if n ~= ip_to_uint(self.lan_ip) then candidates[#candidates + 1] = uint_to_ip(n) end
        end
    end
    info.candidates = #candidates
    local peers = {}
    local seen_ids, seen_macs = {}, {}
    seen_ids[self.id] = true
    if self.lan_mac ~= "" then seen_macs[self.lan_mac] = true end

    local pf = nixio.poll_flags
    local fout, fin, ferr, fhup = pf("out"), pf("in"), pf("err"), pf("hup")
    local batch = 48
    local idx = 1
    local function parse_http_json(raw)
        local sep = raw:find("\r\n\r\n", 1, true)
        local body
        if sep then body = raw:sub(sep + 4)
        else
            local s2 = raw:find("\n\n", 1, true)
            if s2 then body = raw:sub(s2 + 2) else body = raw end
        end
        local ok, obj = pcall(jsonc.parse, body)
        if ok and type(obj) == "table" then return obj end
        return nil
    end

    while idx <= #candidates do
        local list = {}
        local by_sock = {}
        local last = math.min(idx + batch - 1, #candidates)
        for i = idx, last do
            local ip = candidates[i]
            local ok, s = pcall(nixio.socket, "inet", "stream")
            if ok and s then
                s:setblocking(false)
                local okc, cr1, cr2 = pcall(function() return s:connect(ip, PORT) end)
                local connected_now = okc and (cr1 == true or cr1 == 1 or cr1 == 0 or cr1 == 150 or cr1 == "150")
                local in_progress = okc and (cr2 == 150 or cr2 == "150" or cr2 == "EINPROGRESS" or cr2 == true)
                if connected_now or in_progress then
                    local item = { sock = s, ip = ip, phase = "connect", dead = false, data = "" }
                    list[#list + 1] = item
                    by_sock[s] = item
                else
                    pcall(function() s:close() end)
                end
            end
        end
        idx = last + 1

        local wait = {}
        for _, item in ipairs(list) do wait[#wait + 1] = { fd = item.sock, events = fout } end
        local ready = {}
        if #wait > 0 then
            local okp, cnt, evs = pcall(nixio.poll, wait, 350)
            if okp and type(evs) == "table" then
                for _, ev in ipairs(evs) do
                    if ev.fd and ev.revents then ready[ev.fd] = ev.revents end
                end
            end
        end
        -- Send HTTP request only to sockets whose connect completed.
        for _, item in ipairs(list) do
            local rev = ready[item.sock]
            if rev then
                local req = "GET /api/v1/bridge/identity HTTP/1.0\r\nHost: " .. item.ip .. ":" .. PORT ..
                    "\r\nX-Agent-Token: " .. token .. "\r\nAccept: application/json\r\nConnection: close\r\n\r\n"
                local sok, serr = pcall(function() return item.sock:send(req) end)
                if sok and serr and serr > 0 then
                    item.phase = "read"
                else
                    item.dead = true
                    pcall(function() item.sock:close() end)
                end
            else
                item.dead = true
                pcall(function() item.sock:close() end)
            end
        end
        -- Wait up to 900ms for responses.
        local rwait = {}
        for _, item in ipairs(list) do
            if not item.dead and item.phase == "read" then rwait[#rwait + 1] = { fd = item.sock, events = fin } end
        end
        if #rwait > 0 then
            local okp, nready, evs = pcall(nixio.poll, rwait, 900)
            local rdy = {}
            if okp and type(evs) == "table" then
                for _, ev in ipairs(evs) do
                    if ev.fd then rdy[ev.fd] = ev.revents or fin end
                end
            end
            if okp then
                for _, item in ipairs(list) do
                    if not item.dead and item.phase == "read" then
                        local rev = rdy[item.sock]
                        if rev then
                            local data = ""
                            for _ = 1, 4 do
                                local rok, chunk = pcall(function() return item.sock:recv(8192) end)
                                if rok and chunk and #chunk > 0 then
                                    data = data .. chunk
                                    if #data >= 16384 then break end
                                else
                                    break
                                end
                            end
                            item.data = data
                        end
                        pcall(function() item.sock:close() end)
                        item.phase = "done"
                    end
                end
            end
        end
        for _, item in ipairs(list) do
            if not item.dead and item.phase == "read" then
                pcall(function() item.sock:close() end)
                item.phase = "done"
            end
            if item.data and #item.data > 0 then
                if item.data:match("^HTTP/%d%.%d 200") or item.data:find(" 200 ", 1, true) then
                    info.reachable = info.reachable + 1
                    local obj = parse_http_json(item.data)
                    if obj and obj.ok == true and obj.service == SERVICE and type(obj.identity) == "table" then
                        local node = obj.identity
                        node.base_url = "http://" .. item.ip .. ":" .. PORT
                        if not node.agent_version or node.agent_version == "" then node.agent_version = obj.version or "" end
                        node.lan_ip = first_nonempty(node.lan_ip, item.ip)
                        local nid = trim(node.id)
                        if nid == "" then nid = (trim(node.lan_mac):upper():gsub(":", "")) end
                        node.id = nid
                        local nmac = trim(node.lan_mac):upper()
                        local dup = (nid ~= "" and seen_ids[nid]) or (nmac ~= "" and seen_macs[nmac]) or (nid == "" and node.lan_ip == self.lan_ip)
                        if not dup and nid ~= "" then
                            seen_ids[nid] = true
                            if nmac ~= "" then seen_macs[nmac] = true end
                            info.authorized = info.authorized + 1
                            peers[#peers + 1] = node
                        end
                    else
                        info.unauthorized = info.unauthorized + 1
                    end
                end
            end
        end
    end
    table.sort(peers, function(x, y)
        local xi, yi = ip_to_uint(x.lan_ip), ip_to_uint(y.lan_ip)
        if xi and yi then return xi < yi end
        return tostring(x.lan_ip) < tostring(y.lan_ip)
    end)
    if #peers > 64 then
        for i = #peers, 65, -1 do peers[i] = nil end
    end
    local esec, eusec = nixio.gettimeofday()
    local ended_ms = (esec or os.time()) * 1000 + math.floor((eusec or 0) / 1000)
    info.duration_ms = math.max(0, ended_ms - started_ms)
    return arr(peers), info
end

-- ---------------------------------------------------------------------------
-- Actions (reboot / wifi reload / set_wifi / set_lan)
-- ---------------------------------------------------------------------------
local function normalize_wifi_encryption(raw)
    raw = trim(raw):lower()
    if raw == "none" or raw == "open" or raw == "off" then return "none" end
    if raw == "psk" or raw == "psk2" or raw == "psk-mixed" or raw == "sae" or raw == "sae-mixed" then return raw end
    if raw == "wpa2" then return "psk2" end
    if raw == "wpa3" then return "sae" end
    if raw == "wpa2/wpa3" or raw == "wpa2+wpa3" or raw == "psk2+sae" then return "sae-mixed" end
    return nil
end

local function normalize_band(raw)
    raw = trim(raw):lower()
    if raw == "2.4g" or raw == "2.4" or raw == "24" or raw == "2g" or raw == "2.4ghz" then return "2.4G" end
    if raw == "5g" or raw == "5" or raw == "5ghz" then return "5G" end
    return nil
end

local function action_set_wifi(cfg, params, confirm, dry_run, started_ms)
    local w_order, w_secs = parse_uci_file("/etc/config/wireless")
    local band = normalize_band(tostring(params.band or ""))
    if not band then
        return nil, 400, "invalid_band", "band 必须是 2.4G 或 5G"
    end
    local radio, iface = nil, nil
    for _, s in ipairs(w_order) do
        if s.type == "wifi-device" and band_from_hwmode(s.opts.hwmode) == band then radio = s; break end
    end
    if not radio then
        return nil, 400, "radio_not_found", "未找到 " .. band .. " 频段的无线射频"
    end
    for _, s in ipairs(w_order) do
        if s.type == "wifi-iface" and s.opts.device == radio.name then
            if not iface or s.opts.mode == "ap" or (not s.opts.mode or s.opts.mode == "") then
                iface = s
                if s.opts.mode == "ap" then break end
            end
        end
    end
    if not iface then
        return nil, 400, "iface_not_found", "未找到该射频对应的 Wi-Fi 接口"
    end

    local changes = {}
    local function add_change(section, option, value, del)
        changes[#changes + 1] = { section = section, option = option, value = value, delete = del }
    end
    if params.ssid ~= nil then
        local ssid = trim(tostring(params.ssid))
        if ssid == "" then return nil, 400, "invalid_ssid", "SSID 不能为空" end
        if #ssid > 32 then return nil, 400, "invalid_ssid", "SSID 不能超过 32 字节" end
        if ssid:find("[%z\1-\31\127]") then return nil, 400, "invalid_ssid", "SSID 不能包含控制字符" end
        add_change(iface.name, "ssid", ssid, false)
    end
    if params.channel ~= nil then
        local ch = trim(tostring(params.channel))
        if ch ~= "auto" then
            local n = tonumber(ch)
            if not n or n < 1 or n > 196 or math.floor(n) ~= n then
                return nil, 400, "invalid_channel", "channel 必须是 auto 或 1-196 的整数"
            end
        end
        add_change(radio.name, "channel", ch, false)
    end
    if params.enabled ~= nil then
        local en = bool_from(params.enabled)
        add_change(radio.name, "disabled", en and "0" or "1", false)
    end
    local enc_val, enc_explicit = "", false
    if params.encryption ~= nil then
        local raw = trim(tostring(params.encryption))
        if raw ~= "" and raw:lower() ~= "unchanged" then
            local norm = normalize_wifi_encryption(raw)
            if not norm then
                return nil, 400, "invalid_encryption", "不支持的加密方式（可选：none / psk / psk2 / psk-mixed / sae / sae-mixed）"
            end
            enc_val = norm; enc_explicit = true
            add_change(iface.name, "encryption", norm, false)
            if norm == "none" then add_change(iface.name, "key", nil, true) end
        end
    end
    if params.key ~= nil then
        local key = tostring(params.key)
        if key ~= "" then
            if #key < 8 or #key > 63 then return nil, 400, "invalid_key", "Wi-Fi 密码长度必须在 8-63 个字符之间" end
            local key_ok = true
            for i = 1, #key do
                local b = key:byte(i)
                if b < 32 or b > 126 then key_ok = false; break end
            end
            if not key_ok then
                return nil, 400, "invalid_key", "Wi-Fi 密码只能包含可打印 ASCII 字符"
            end
            if not enc_explicit then add_change(iface.name, "encryption", "psk2", false) end
            add_change(iface.name, "key", key, false)
        end
    end
    if enc_explicit and enc_val ~= "none" then
        local newkey = params.key ~= nil and tostring(params.key) ~= ""
        local existing = trim(iface.opts.key or "")
        if not newkey and existing == "" then
            return nil, 400, "invalid_key", "切换为加密网络需要填写密码（8-63 位）"
        end
    end
    if #changes == 0 then
        return nil, 400, "no_changes", "没有需要修改的参数（支持 ssid / channel / enabled / encryption / key）"
    end
    local public = arr({})
    for _, ch in ipairs(changes) do
        if ch.delete then
            public[#public + 1] = { section = ch.section, option = ch.option, action = "delete" }
        elseif ch.option == "key" then
            public[#public + 1] = { section = ch.section, option = ch.option, value = "******" }
        else
            public[#public + 1] = { section = ch.section, option = ch.option, value = ch.value }
        end
    end
    if dry_run then
        return { dry_run = true, radio = radio.name, iface = iface.name, planned = public }, nil
    end
    for _, ch in ipairs(changes) do
        if ch.delete then
            run_cmd("uci -q delete " .. sh_quote("wireless." .. ch.section .. "." .. ch.option))
        else
            local ok = run_cmd("uci -q set " .. sh_quote("wireless." .. ch.section .. "." .. ch.option .. "=" .. tostring(ch.value)))
            if not ok then return nil, 500, "uci_set_failed", "uci set 失败" end
        end
    end
    if not run_cmd("uci commit wireless") then
        return nil, 500, "uci_commit_failed", "uci commit 失败"
    end
    local t0 = os.time()
    sh("/sbin/wifi reload >/dev/null 2>&1")
    local took = (os.time() - t0) * 1000
    return {
        accepted = true, radio = radio.name, iface = iface.name, changes = public,
        reloaded = true, took_ms = took, output = "",
    }, nil
end

local function action_set_lan(cfg, params, confirm, dry_run, started_ms)
    local order, secs = parse_uci_file("/etc/config/network")
    local lan = find_interface_section(order, "lan")
    if not lan then return nil, 400, "lan_not_found", "未找到 lan 接口" end
    local changes = {}
    local function setopt(section, opt, value) changes[#changes + 1] = { section = section, option = opt, value = value } end
    if params.ipaddr ~= nil then
        local ip = trim(tostring(params.ipaddr))
        if not ip_to_uint(ip) then return nil, 400, "invalid_ip", "ipaddr 不是合法 IPv4" end
        setopt("lan", "ipaddr", ip)
    end
    if params.netmask ~= nil then
        local nm = trim(tostring(params.netmask))
        if not netmask_bits(nm) then return nil, 400, "invalid_netmask", "netmask 不合法" end
        setopt("lan", "netmask", nm)
    end
    local d_order, d_secs = parse_uci_file("/etc/config/dhcp")
    local dsec = find_dhcp_section(d_order, "lan")
    local dhcp_section = dsec and dsec.name or "lan"
    if params.leasetime ~= nil then setopt("dhcp." .. dhcp_section, "leasetime", trim(tostring(params.leasetime))) end
    if params.dhcp_start ~= nil then setopt("dhcp." .. dhcp_section, "start", trim(tostring(params.dhcp_start))) end
    if params.dhcp_end ~= nil then
        local s = tonumber(trim(tostring(params.dhcp_start or (dsec and dsec.opts.start) or 100))) or 100
        local e = tonumber(trim(tostring(params.dhcp_end))) or 0
        if e >= s then setopt("dhcp." .. dhcp_section, "limit", tostring(e - s + 1)) end
    end
    if params.dhcp_enabled ~= nil then
        local en = bool_from(params.dhcp_enabled)
        setopt("dhcp." .. dhcp_section, "ignore", en and "0" or "1")
    end
    if #changes == 0 then return nil, 400, "no_changes", "没有需要修改的 LAN 参数" end
    local public = arr({})
    for _, ch in ipairs(changes) do public[#public + 1] = ch end
    if dry_run then return { dry_run = true, planned = public }, nil end
    for _, ch in ipairs(changes) do
        if not run_cmd("uci -q set " .. sh_quote(ch.section .. "." .. ch.option .. "=" .. tostring(ch.value))) then
            return nil, 500, "uci_set_failed", "uci set 失败: " .. ch.section
        end
    end
    run_cmd("uci commit network")
    run_cmd("uci commit dhcp")
    sh("/etc/init.d/network reload >/dev/null 2>&1")
    sh("/etc/init.d/dnsmasq reload >/dev/null 2>&1")
    return { accepted = true, changes = public, reloaded = true }, nil
end

local function handle_action(cfg, method, body)
    if method ~= "POST" then return 405, "method_not_allowed", { ok = false, code = "method_not_allowed", error = "只支持 POST" } end
    if not cfg.allow_write then
        return 403, "forbidden", { ok = false, code = "write_disabled", error = "插件配置已关闭写操作（allow_write=0）" }
    end
    local okp, req = pcall(jsonc.parse, body or "")
    if not okp or type(req) ~= "table" then
        return 400, "bad_request", { ok = false, code = "bad_request", error = "请求体不是合法 JSON" }
    end
    local action = trim(tostring(req.action or ""))
    if action == "" then return 400, "bad_request", { ok = false, code = "bad_request", error = "缺少 action" } end
    local params = type(req.params) == "table" and req.params or {}
    local confirm = req.confirm == true
    local dry_run = req.dry_run == true
    local started = os.time()
    local res, errcode, errcode_name, errmsg
    if action == "reboot" then
        if not confirm and not dry_run then
            return 400, "bad_request", { ok = false, code = "confirm_required", error = "重启操作需要 confirm=true" }
        end
        if dry_run then res = { dry_run = true, planned = arr({ "reboot" }) }
        else
            os.execute("(sleep 1; reboot) >/dev/null 2>&1 &")
            res = { accepted = true, message = "设备将在 1 秒内重启" }
        end
    elseif action == "wifi_reload" then
        if dry_run then res = { dry_run = true, planned = arr({ "wifi reload" }) }
        else
            local t0 = os.time()
            local out = sh("/sbin/wifi reload >/dev/null 2>&1")
            res = { accepted = true, reloaded = true, took_ms = (os.time() - t0) * 1000, output = out:sub(1, 200) }
        end
    elseif action == "set_wifi" then
        res, errcode, errcode_name, errmsg = action_set_wifi(cfg, params, confirm, dry_run, started)
    elseif action == "set_lan" then
        res, errcode, errcode_name, errmsg = action_set_lan(cfg, params, confirm, dry_run, started)
    else
        return 400, "bad_request", { ok = false, code = "unsupported_action", error = "不支持的 action: " .. action }
    end
    if not res then
        return errcode or 500, "error", { ok = false, code = errcode_name or "action_failed", error = errmsg or "操作失败" }
    end
    local took = (os.time() - started) * 1000
    return 200, "ok", { ok = true, action = action, result = res, took_ms = took }
end

-- ---------------------------------------------------------------------------
-- HTTP / CGI dispatch
-- ---------------------------------------------------------------------------
local function get_method()
    if CTX then return trim(CTX.method or "GET"):upper() end
    return trim(os.getenv("REQUEST_METHOD") or "GET"):upper()
end

local function get_path()
    if CTX then return CTX.path or "/" end
    local uri = os.getenv("REQUEST_URI") or os.getenv("SCRIPT_NAME") or "/"
    return (uri:match("^[^?]+") or uri)
end

local function get_header(name)
    if CTX then
        return trim((CTX.headers or {})[name:lower()] or "")
    end
    local v = os.getenv("HTTP_" .. name:upper():gsub("-", "_"))
    if v and v ~= "" then return trim(v) end
    if name:lower() == "authorization" then
        v = os.getenv("REDIRECT_HTTP_AUTHORIZATION")
        if v and v ~= "" then return trim(v) end
    end
    return ""
end

local function get_remote()
    if CTX then return trim(CTX.remote or "") end
    return trim(os.getenv("REMOTE_ADDR") or "")
end

local function request_token()
    local tok = get_header("X-Agent-Token")
    if tok == "" then
        local auth = get_header("Authorization")
        local low = auth:lower()
        if low:sub(1, 7) == "bearer " then
            tok = trim(auth:sub(8))
        end
    end
    return tok
end

local function valid_agent_token(tok)
    if #tok < 8 or #tok > 512 then return false end
    for i = 1, #tok do
        local b = tok:byte(i)
        if b < 0x21 or b > 0x7e then return false end
    end
    return true
end

local function token_equal(a, b)
    if #a ~= #b then return false end
    local diff = 0
    for i = 1, #a do
        if a:byte(i) ~= b:byte(i) then diff = diff + 1 end
    end
    return diff == 0
end

local function read_body()
    if CTX then
        if CTX.too_large then return nil end
        return CTX.raw_body or ""
    end
    local len = tonumber(os.getenv("CONTENT_LENGTH") or "0") or 0
    if len <= 0 then return "" end
    if len > 65536 then return nil end
    local data = io.read(len)
    return data or ""
end

local responded = false
local function respond(code, reason, obj)
    if responded then return end
    responded = true
    local body = json_encode(obj) .. "\n"
    if CTX then
        CTX.response = "HTTP/1.1 " .. tostring(code) .. " " .. tostring(reason) ..
            "\r\nContent-Type: application/json; charset=utf-8" ..
            "\r\nCache-Control: no-store" ..
            "\r\nContent-Length: " .. tostring(#body) ..
            "\r\nConnection: close\r\n\r\n" .. body
        return
    end
    io.write("Status: " .. tostring(code) .. " " .. tostring(reason) .. "\r\n")
    io.write("Content-Type: application/json; charset=utf-8\r\n")
    io.write("Cache-Control: no-store\r\n")
    io.write("Connection: close\r\n\r\n")
    io.write(body)
end

local function authorize(cfg)
    if cfg.token == "" then
        respond(503, "Service Unavailable", { ok = false, code = "token_not_configured", error = "插件尚未下发 Token，请在 NAS 管理端注册设备后点击“一键下发 API Token”" })
        return false
    end
    local tok = request_token()
    if not token_equal(tok, cfg.token) then
        log_line("WARN unauthorized " .. get_method() .. " " .. get_path() .. " from " .. get_remote())
        respond(401, "Unauthorized", { ok = false, code = "unauthorized", error = "invalid token" })
        return false
    end
    return true
end

local function handle_register(cfg, method)
    if method ~= "POST" then
        respond(405, "Method Not Allowed", { ok = false, code = "method_not_allowed", error = "只支持 POST" })
        return
    end
    local body = read_body()
    if not body then respond(413, "Payload Too Large", { ok = false, code = "payload_too_large", error = "请求体过大" }); return end
    local okp, req = pcall(jsonc.parse, body)
    if not okp or type(req) ~= "table" then
        respond(400, "Bad Request", { ok = false, code = "bad_request", error = "请求体不是合法 JSON" })
        return
    end
    local tok = trim(tostring(req.token or ""))
    if not valid_agent_token(tok) then
        respond(400, "Bad Request", { ok = false, code = "invalid_token", error = "Token 长度需为 8-512 且仅包含可打印 ASCII 字符（不含空白）" })
        return
    end
    local current = cfg.token
    if current ~= "" then
        local given = request_token()
        if not token_equal(given, current) then
            respond(409, "Conflict", { ok = false, code = "already_registered", error = "插件已配置 Token，首次注册接口已关闭；轮换需携带当前 Token" })
            return
        end
    end
    local cmd = "uci -q set " .. sh_quote("openwrt_manager.main.token=" .. tok) .. " && uci -q commit openwrt_manager && chmod 600 " .. sh_quote(CFG_PATH)
    if not run_cmd(cmd) then
        respond(500, "Internal Server Error", { ok = false, code = "uci_set_failed", error = "写入 Token 失败" })
        return
    end
    log_line("INFO API token registered from " .. get_remote() .. " rotated=" .. tostring(current ~= ""))
    respond(200, "OK", { ok = true, registered = true, rotated = current ~= "", token_configured = true, version = VERSION })
end

local function dispatch()
    local method = get_method()
    local path = get_path()
    local cfg = load_cfg()
    local started = os.time()

    if not source_allowed(cfg, get_remote()) then
        log_line("WARN blocked " .. tostring(method) .. " " .. tostring(path) .. " from " .. get_remote() .. " (not in whitelist)")
        respond(403, "Forbidden", { ok = false, code = "ip_not_allowed", error = "来源 IP 不在插件白名单中" })
        return
    end
    if path == "/api/v1/health" then
        if method ~= "GET" then respond(405, "Method Not Allowed", { ok = false, code = "method_not_allowed", error = "只支持 GET" }); return end
        respond(200, "OK", { ok = true, service = SERVICE, version = VERSION, bridge = true, token_configured = cfg.token ~= "" })
        return
    end
    if path == "/api/v1/register" then
        handle_register(cfg, method)
        return
    end
    local known = {
        ["/api/v1/status"] = true, ["/api/v1/backup"] = true, ["/api/v1/action"] = true,
        ["/api/v1/version"] = true, ["/api/v1/traffic"] = true, ["/api/v1/packages"] = true,
        ["/api/v1/packages/install"] = true, ["/api/v1/packages/remove"] = true, ["/api/v1/network"] = true,
        ["/api/v1/bridge/identity"] = true, ["/api/v1/bridge/peers"] = true,
    }
    if not known[path] then
        respond(404, "Not Found", { ok = false, code = "not_found", error = "not found" })
        return
    end
    if not authorize(cfg) then return end

    if path == "/api/v1/status" then
        if method ~= "GET" then respond(405, "Method Not Allowed", { ok = false, code = "method_not_allowed", error = "只支持 GET" }); return end
        local snap = collect_snapshot()
        log_line("INFO " .. method .. " " .. path .. " -> 200 (" .. tostring((os.time() - started) * 1000) .. "ms) from " .. get_remote())
        respond(200, "OK", snap)
    elseif path == "/api/v1/version" then
        respond(200, "OK", { ok = true, version = VERSION })
    elseif path == "/api/v1/traffic" then
        if method ~= "GET" then respond(405, "Method Not Allowed", { ok = false, code = "method_not_allowed", error = "只支持 GET" }); return end
        respond(200, "OK", traffic_payload())
    elseif path == "/api/v1/packages" then
        if method ~= "GET" then respond(405, "Method Not Allowed", { ok = false, code = "method_not_allowed", error = "只支持 GET" }); return end
        local result, err = collect_packages()
        if not result then
            respond(500, "Internal Server Error", { ok = false, code = "list_packages_failed", error = err or "读取软件包列表失败" })
        else
            respond(200, "OK", result)
        end
    elseif path == "/api/v1/packages/remove" then
        if method ~= "POST" then respond(405, "Method Not Allowed", { ok = false, code = "method_not_allowed", error = "只支持 POST" }); return end
        if not cfg.allow_write then
            respond(403, "Forbidden", { ok = false, code = "write_disabled", error = "插件配置已关闭写操作（allow_write=0）" })
            return
        end
        local body = read_body()
        if not body then respond(413, "Payload Too Large", { ok = false, code = "payload_too_large", error = "请求体过大" }); return end
        local okp, req = pcall(jsonc.parse, body or "")
        if not okp or type(req) ~= "table" then
            respond(400, "Bad Request", { ok = false, code = "bad_request", error = "请求体不是合法 JSON" })
            return
        end
        local result, errcode, errmsg = remove_package(req.name)
        if not result then
            local status = (errcode == "missing_name" or errcode == "invalid_name" or errcode == "no_package_manager") and 400 or 500
            respond(status, status == 400 and "Bad Request" or "Internal Server Error", { ok = false, code = errcode or "remove_failed", error = errmsg or "卸载应用失败" })
        else
            log_line("INFO remove package " .. tostring(result.package) .. " ok (" .. tostring(result.took_ms) .. "ms) manager=" .. tostring(result.manager))
            respond(200, "OK", result)
        end
    elseif path == "/api/v1/network" then
        if method ~= "GET" then respond(405, "Method Not Allowed", { ok = false, code = "method_not_allowed", error = "只支持 GET" }); return end
        respond(200, "OK", collect_network())
    elseif path == "/api/v1/action" then
        local body = read_body()
        if not body then respond(413, "Payload Too Large", { ok = false, code = "payload_too_large", error = "请求体过大" }); return end
        local code, reason, obj = handle_action(cfg, method, body)
        log_line("INFO action " .. tostring(obj and obj.action or "") .. " -> " .. tostring(code) .. " from " .. get_remote())
        respond(code, reason, obj)
    elseif path == "/api/v1/bridge/identity" then
        if method ~= "GET" then respond(405, "Method Not Allowed", { ok = false, code = "method_not_allowed", error = "只支持 GET" }); return end
        respond(200, "OK", { ok = true, service = SERVICE, version = VERSION, identity = bridge_node() })
    elseif path == "/api/v1/bridge/peers" then
        if method ~= "GET" then respond(405, "Method Not Allowed", { ok = false, code = "method_not_allowed", error = "只支持 GET" }); return end
        local self = bridge_node()
        local peers, info = scan_bridge_peers(cfg.token)
        respond(200, "OK", { ok = true, service = SERVICE, version = VERSION, self = self, peers = peers, scan = info })
    elseif path == "/api/v1/backup" then
        respond(501, "Not Implemented", { ok = false, code = "not_supported", error = "lite 版不支持配置备份" })
    else
        respond(501, "Not Implemented", { ok = false, code = "not_supported", error = "lite 版不支持该功能" })
    end
end

local function http_response_text(code, reason, obj)
    local body = json_encode(obj) .. "\n"
    return "HTTP/1.1 " .. tostring(code) .. " " .. tostring(reason) ..
        "\r\nContent-Type: application/json; charset=utf-8" ..
        "\r\nCache-Control: no-store" ..
        "\r\nContent-Length: " .. tostring(#body) ..
        "\r\nConnection: close\r\n\r\n" .. body
end

local function serve()
    pcall(nixio.signal, 13, "ign") -- SIGPIPE
    os.execute("mkdir -p " .. STATE_DIR)
    local cfg = load_cfg()
    ensure_firewall(cfg)
    local port = tonumber((cfg.listen or ""):match(":(%d+)$")) or PORT
    local srv = nixio.socket("inet", "stream")
    if not srv then log_line("ERROR create socket failed"); return end
    pcall(function() srv:setopt("socket", "reuseaddr", 1) end)
    local okb, errb = srv:bind("0.0.0.0", port)
    if not okb then
        log_line("ERROR bind 0.0.0.0:" .. port .. " failed: " .. tostring(errb))
        return
    end
    srv:listen(64)
    srv:setblocking(false)
    log_line("INFO openwrt-manager-lite " .. VERSION .. " listening 0.0.0.0:" .. port)

    local pf = nixio.poll_flags
    local fin, fout, ferr, fhup = pf("in"), pf("out"), pf("err"), pf("hup")
    local clients = {}
    local function close_client(sock)
        pcall(function() sock:close() end)
        clients[sock] = nil
    end

    while true do
        local pfds = { { fd = srv, events = fin } }
        local now = os.time()
        for sock, cl in pairs(clients) do
            if cl.state == "read" then
                pfds[#pfds + 1] = { fd = sock, events = fin }
            elseif cl.state == "write" then
                pfds[#pfds + 1] = { fd = sock, events = fout }
            end
        end
        local okp, nready, evs = pcall(nixio.poll, pfds, 1000)
        for sock, cl in pairs(clients) do
            if now - cl.started > 75 then close_client(sock) end
        end
        if okp and nready and nready > 0 and type(evs) == "table" then
            for _, ev in ipairs(evs) do
                local sock = ev.fd
                local rev = ev.revents or 0
                if sock == srv then
                    while true do
                        local cs, ip = srv:accept()
                        if not cs then break end
                        cs:setblocking(false)
                        local count = 0
                        for _ in pairs(clients) do count = count + 1 end
                        if count >= 48 then
                            pcall(function() cs:close() end)
                        else
                            clients[cs] = { buf = "", out = "", pos = 1, state = "read", started = os.time(), remote = tostring(ip or "") }
                        end
                    end
                else
                    local cl = clients[sock]
                    if cl then
                        if cl.state == "read" then
                            local chunk, rerr = sock:recv(8192)
                            if chunk and #chunk > 0 then
                                cl.buf = cl.buf .. chunk
                                if #cl.buf > 131072 then
                                    close_client(sock)
                                else
                                    local hdr_end = cl.buf:find("\r\n\r\n", 1, true)
                                    if hdr_end then
                                        local head = cl.buf:sub(1, hdr_end - 1)
                                        local le = head:find("\r\n", 1, true)
                                        local reqline = le and head:sub(1, le - 1) or head
                                        local rest = le and head:sub(le + 2) or ""
                                        local method, rawpath = reqline:match("^(%u+)%s+(%S+)")
                                        if not method or not rawpath then
                                            cl.out = http_response_text(400, "Bad Request", { ok = false, code = "bad_request", error = "invalid HTTP request" })
                                            cl.pos = 1
                                            cl.state = "write"
                                        else
                                            local path = rawpath:match("^[^?]+") or rawpath
                                            local headers = {}
                                            for line in (rest .. "\n"):gmatch("([^\n]*)\n") do
                                                line = line:gsub("\r$", "")
                                                local k, v = line:match("^([^:]+):%s*(.*)$")
                                                if k then headers[trim(k):lower()] = trim(v) end
                                            end
                                            local clen = tonumber(headers["content-length"] or "0") or 0
                                            local total = hdr_end + 3 + clen
                                            if #cl.buf >= total then
                                                local body = cl.buf:sub(hdr_end + 4, hdr_end + 4 + clen - 1)
                                                if clen > 65536 then
                                                    cl.out = http_response_text(413, "Payload Too Large", { ok = false, code = "payload_too_large", error = "请求体过大" })
                                                    cl.pos = 1
                                                    cl.state = "write"
                                                else
                                                    cl.state = "busy"
                                                    CTX = {
                                                        method = method, path = path, headers = headers,
                                                        remote = cl.remote, raw_body = body, too_large = false,
                                                        response = nil,
                                                    }
                                                    responded = false
                                                    local okd, er = xpcall(dispatch, function(e)
                                                        return tostring(e) .. "\n" .. debug.traceback()
                                                    end)
                                                    if not okd then log_line("ERROR " .. tostring(er)) end
                                                    if not CTX or not CTX.response then
                                                        responded = false
                                                        respond(500, "Internal Server Error", { ok = false, code = "internal_error", error = tostring(er or "no response") })
                                                    end
                                                    local resp = (CTX and CTX.response) or http_response_text(500, "Internal Server Error", { ok = false, code = "internal_error", error = "no response" })
                                                    CTX = nil
                                                    responded = false
                                                    cl.out = resp
                                                    cl.pos = 1
                                                    cl.state = "write"
                                                end
                                            end
                                        end
                                    end
                                end
                            elseif not chunk then
                                if rerr and rerr ~= "EAGAIN" and rerr ~= "EWOULDBLOCK" then close_client(sock) end
                            else
                                close_client(sock)
                            end
                        elseif cl.state == "write" then
                            local chunk = cl.out:sub(cl.pos, cl.pos + 16383)
                            if #chunk == 0 then
                                close_client(sock)
                            else
                                local okw, n, serr = pcall(function() return sock:send(chunk) end)
                                if okw and n and n > 0 then
                                    cl.pos = cl.pos + n
                                    if cl.pos > #cl.out then close_client(sock) end
                                elseif serr and (serr == "EAGAIN" or serr == "EWOULDBLOCK") then
                                    -- wait for next poll
                                else
                                    close_client(sock)
                                end
                            end
                        end
                    end
                end
            end
        end
    end
end

if type(arg) == "table" and arg[1] == "serve" then
    serve()
elseif type(arg) == "table" and arg[1] == "pushback" then
    local cfg = load_cfg()
    local state = traffic_load(cfg)
    if state then
        traffic_save(true)
        local okpushed = traffic_push_manager(cfg, true, 2500)
        log_line("INFO traffic pushback -> " .. tostring(okpushed))
    end
else
    local ok, err = xpcall(dispatch, function(e)
        return tostring(e) .. "\n" .. debug.traceback()
    end)
    if not ok then
        log_line("ERROR " .. tostring(err))
        if not responded then
            respond(500, "Internal Server Error", { ok = false, code = "internal_error", error = tostring(err) })
        end
    end
end