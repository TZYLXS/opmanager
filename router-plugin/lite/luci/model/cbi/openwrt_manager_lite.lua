-- QWRT管理器 Lite（opmanager-lite）LuCI CBI 配置模型
local sys = require "luci.sys"

m = Map("openwrt_manager", translate("QWRT管理器 Lite"),
	translate("QWRT管理器精简路由插件（纯 Lua）：向飞牛 NAS 提供状态采集、Wi-Fi 配置与 Bridge 菊花链注册，并监听 8898 端口提供 /api/v1/* 接口。"))

m:section(SimpleSection).template = "openwrt_manager_lite/status"

s = m:section(NamedSection, "main", "openwrt_manager", translate("插件设置"))
s.addremove = false
s.anonymous = true

o = s:option(Flag, "enabled", translate("启用插件服务"))
o.default = "1"
o.rmempty = false
o.description = translate("关闭后开机不会启动 opm.lua 服务，管理端将无法采集该路由器。")

o = s:option(Value, "listen", translate("监听地址"))
o.default = "0.0.0.0:8898"
o.placeholder = "0.0.0.0:8898"
o.rmempty = false
o.description = translate("默认 0.0.0.0:8898。lite 版固定绑定所有地址，此处端口会生效；修改后保存并应用会自动重启插件服务。")
o.validate = function(self, value)
	value = (value or ""):gsub("^%s+", ""):gsub("%s+$", "")
	if not value:match("^[%w%._%-]*:%d+$") then
		return nil, translate("格式示例：0.0.0.0:8898")
	end
	return value
end

o = s:option(Value, "token", translate("访问令牌"))
o.password = true
o.rmempty = false
o.placeholder = translate("留空等待 NAS 管理端下发")
o.description = translate("NAS 端需使用同一令牌（X-Agent-Token）。默认留空，由管理端“一键下发 API Token”注册后自动写入；也可在管理端无法下发时手工填写同一令牌。留空时仅开放健康检查与注册接口，状态/动作请求会被拒绝。")
o.validate = function(self, value)
	value = (value or ""):gsub("^%s+", ""):gsub("%s+$", "")
	if value == "" then
		return ""
	end
	if not value:match("^[%w_%-]+$") then
		return nil, translate("令牌只能包含字母、数字、下划线和连字符")
	end
	return value
end

o = s:option(Flag, "allow_write", translate("允许写操作"))
o.default = "1"
o.rmempty = false
o.description = translate("允许来自 NAS 的重启、修改 Wi-Fi、重载无线等操作；关闭后仅允许读取状态。")

o = s:option(Value, "manager_url", translate("管理端地址（流量回写）"))
o.default = ""
o.placeholder = translate("例如 http://10.5.4.70:8891")
o.rmempty = false
o.description = translate("可选。填写 QWRT 管理器 NAS 地址后，Lite 版流量统计会定期回写管理端；路由器重启导致 /tmp 清空后，会从管理端恢复本周流量统计。")
o.validate = function(self, value)
	value = (value or ""):gsub("^%s+", ""):gsub("%s+$", ""):gsub("/+$", "")
	if value == "" then
		return ""
	end
	if not value:match("^https?://[^%s/]+") then
		return nil, translate("格式示例：http://10.5.4.70:8891")
	end
	return value
end

o = s:option(Flag, "firewall_auto", translate("启动时自动放行防火墙"))
o.default = "1"
o.rmempty = false
o.description = translate("开启后插件启动时会自动在 OpenWrt 防火墙创建 TCP 8898 放行规则，并随配置更新；关闭时会清理本插件创建的规则。")

o = s:option(Value, "firewall_whitelist", translate("防火墙来源白名单"))
o.default = ""
o.placeholder = translate("留空表示放行 0.0.0.0/0")
o.rmempty = false
o.description = translate("可选，填 IP 或 CIDR，多个用逗号分隔（如 10.5.4.70,192.168.1.0/24）。留空表示放行所有来源（0.0.0.0/0）；填写后只放行白名单来源，同时 HTTP 接口也只接受这些来源。")
o.validate = function(self, value)
	value = (value or ""):gsub("^%s+", ""):gsub("%s+$", "")
	if value == "" then
		return ""
	end
	for item in value:gmatch("[^,%s]+") do
		if item == "*" or item == "0.0.0.0/0" then
			return value
		end
		local ip, prefix = item:match("^(%d+%.%d+%.%d+%.%d+)/(%d+)$")
		if ip then
			if tonumber(prefix) > 32 then
				return nil, translate("白名单 CIDR 掩码无效：") .. item
			end
			for oct in ip:gmatch("%d+") do
				if tonumber(oct) > 255 then
					return nil, translate("白名单 IP 无效：") .. item
				end
			end
		elseif not item:match("^%d+%.%d+%.%d+%.%d+$") then
			return nil, translate("白名单格式示例：10.5.4.70,192.168.1.0/24")
		else
			for oct in item:gmatch("%d+") do
				if tonumber(oct) > 255 then
					return nil, translate("白名单 IP 无效：") .. item
				end
			end
		end
	end
	return value
end

function m.on_after_commit(self)
	sys.call("chmod 600 /etc/config/openwrt_manager >/dev/null 2>&1; /etc/init.d/openwrt-manager-lite restart >/dev/null 2>&1")
end

return m