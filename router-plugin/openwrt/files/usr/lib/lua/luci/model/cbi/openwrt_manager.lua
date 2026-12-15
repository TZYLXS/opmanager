-- QWRT管理器 路由插件（openwrt-manager-agent）CBI 配置模型
local sys = require "luci.sys"

m = Map("openwrt_manager", translate("QWRT管理器"),
	translate("OpenWRT / QWRT 路由器侧代理插件：向飞牛 NAS 上的「QWRT管理器」提供系统、CPU、内存、PPE0/PPE1、连接数、各网口速率与流量、WiFi 与终端数据，并接收重启、Wi-Fi 设置、网络唤醒与配置备份等操作。纯静态 Go 二进制，无额外运行时依赖。"))

m:section(SimpleSection).template = "openwrt_manager/status"

s = m:section(NamedSection, "main", "manager", translate("代理设置"))
s.addremove = false
s.anonymous = true

o = s:option(Flag, "enabled", translate("启用代理服务"))
o.default = "1"
o.rmempty = false
o.description = translate("关闭后开机不会启动，等同禁用服务。")

o = s:option(Value, "listen", translate("监听地址"))
o.default = "0.0.0.0:8898"
o.placeholder = "0.0.0.0:8898"
o.rmempty = false
o.description = translate("监听在路由器 LAN 侧（默认 0.0.0.0:8898），仅建议在可信局域网内使用，并保持令牌开启。修改后保存并应用会自动重启代理。")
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
o.description = translate("NAS 端需填写同一令牌（X-Agent-Token）。令牌为空时插件拒绝所有状态/动作请求。修改后保存并应用，NAS 端同步更新即可。")
o.validate = function(self, value)
	value = (value or ""):gsub("^%s+", ""):gsub("%s+$", "")
	if value == "" then
		return nil, translate("请填写访问令牌（建议 32 位随机字符）")
	end
	if not value:match("^[%w_%-]+$") then
		return nil, translate("令牌只能包含字母、数字、下划线和连字符")
	end
	return value
end

o = s:option(Flag, "allow_write", translate("允许写操作"))
o.default = "1"
o.rmempty = false
o.description = translate("允许来自 NAS 的重启、修改 Wi-Fi、Wi-Fi 重载、网络唤醒等操作；关闭后仅可读取与备份。")

o = s:option(Value, "log_limit", translate("日志保留行数"))
o.default = "200"
o.placeholder = "200"
o.datatype = "uinteger"
o.description = translate("供状态页读取的最近日志行数。")

return m