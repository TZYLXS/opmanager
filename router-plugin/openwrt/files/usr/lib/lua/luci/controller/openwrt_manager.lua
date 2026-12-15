-- QWRT管理器 路由插件（openwrt-manager-agent）Lua LuCI 控制器
module("luci.controller.openwrt_manager", package.seeall)

function index()
	if not nixio.fs.access("/etc/config/openwrt_manager") then
		return
	end
	entry({"admin", "services", "openwrt_manager"}, cbi("openwrt_manager"), _("QWRT管理器"), 61).dependent = true
end