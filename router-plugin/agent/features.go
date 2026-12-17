package main

import (
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
)

// USBWANConfigInfo 描述路由器的 USB_WAN 配置与运行状态。
type USBWANConfigInfo struct {
	Supported    bool   `json:"supported"`
	Configurable bool   `json:"configurable"`
	Configured   bool   `json:"configured"`
	Section      string `json:"section"`
	Ifname       string `json:"ifname"`
	Proto        string `json:"proto"`
	Mode         string `json:"mode"`
	Auto         bool   `json:"auto"`
	Present      bool   `json:"present"`
	Link         string `json:"link"`
	Driver       string `json:"driver"`
}

// NetFeatureInfo 描述路由器的转发/加速与 TCP 拥塞控制能力。
type NetFeatureInfo struct {
	USBWANSupported         bool     `json:"usb_wan_supported"`
	FlowOffloadingSupported bool     `json:"flow_offloading_supported"`
	FlowOffloadingEnabled   bool     `json:"flow_offloading_enabled"`
	FlowOffloadingHW        bool     `json:"flow_offloading_hw"`
	FastpathEngine          string   `json:"fastpath_engine"`
	FullconeSupported       bool     `json:"fullcone_supported"`
	FullconeMode            int      `json:"fullcone_mode"`
	FullconeName            string   `json:"fullcone_name"`
	TCPCongestionControl    string   `json:"tcp_congestion_control"`
	TCPAvailable            []string `json:"tcp_available"`
	RenoSupported           bool     `json:"reno_supported"`
}

func uciAutoEnabled(sec *uciShowSection) bool {
	if sec == nil {
		return false
	}
	v := strings.ToLower(strings.TrimSpace(sec.Opts["auto"]))
	switch v {
	case "0", "false", "off", "no", "disabled":
		return false
	default:
		return true
	}
}

func findDefaultsSection(cfg *uciShowConfig) *uciShowSection {
	if cfg == nil {
		return nil
	}
	for _, name := range cfg.Order {
		if sec := cfg.Secs[name]; sec != nil && sec.Type == "defaults" {
			return sec
		}
	}
	return nil
}

func findTurboACCConfig(cfg *uciShowConfig) *uciShowSection {
	if cfg == nil {
		return nil
	}
	for _, name := range cfg.Order {
		sec := cfg.Secs[name]
		if sec == nil || sec.Type != "turboacc" {
			continue
		}
		if name == "config" || sec.Opts["fastpath"] != "" || sec.Opts["fullcone"] != "" || sec.Opts["tcpcca"] != "" {
			if name != "global" {
				return sec
			}
		}
	}
	// 回退：任何带配置项的 turboacc section
	for _, name := range cfg.Order {
		sec := cfg.Secs[name]
		if sec != nil && sec.Type == "turboacc" && name != "global" {
			return sec
		}
	}
	return nil
}

// findUSBWANSection 查找 UCI network 中 USB_WAN（或 device=usbN）接口。
func findUSBWANSection(cfg *uciShowConfig) (string, *uciShowSection) {
	if cfg == nil {
		return "USB_WAN", nil
	}
	for _, name := range cfg.Order {
		sec := cfg.Secs[name]
		if sec == nil || sec.Type != "interface" {
			continue
		}
		low := strings.ToLower(name)
		if low == "usb_wan" || (strings.Contains(low, "usb") && strings.Contains(low, "wan")) {
			return name, sec
		}
	}
	for _, name := range cfg.Order {
		sec := cfg.Secs[name]
		if sec == nil || sec.Type != "interface" {
			continue
		}
		dev := strings.ToLower(strings.TrimSpace(firstNonEmpty(sec.Opts["device"], sec.Opts["ifname"])))
		if isUSBNetName(dev) {
			return name, sec
		}
	}
	return "USB_WAN", nil
}

func isUSBNetName(name string) bool {
	name = strings.ToLower(strings.TrimSpace(name))
	if !strings.HasPrefix(name, "usb") || len(name) < 4 {
		return false
	}
	for _, r := range name[3:] {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

// packageInstalled 通过 opkg/apk 本地数据库判断软件包是否已安装（避免每次 opkg 调用）。
func packageInstalled(pkg string) bool {
	if pkg == "" {
		return false
	}
	for _, suffix := range []string{".control", ".list"} {
		if _, err := os.Stat("/usr/lib/opkg/info/" + pkg + suffix); err == nil {
			return true
		}
	}
	if status := readFileString("/usr/lib/opkg/status"); status != "" {
		for _, line := range strings.Split(status, "\n") {
			line = strings.TrimSpace(line)
			if line == "Package: "+pkg {
				return true
			}
		}
	}
	if apk := readFileString("/lib/apk/db/installed"); apk != "" {
		for _, line := range strings.Split(apk, "\n") {
			if strings.TrimSpace(line) == "P:"+pkg {
				return true
			}
		}
	}
	return false
}

func sysfsExists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

func readUSBWANDriver(ifname string) string {
	uevent := readFileString(filepath.Join("/sys/class/net", ifname, "device/uevent"))
	for _, line := range strings.Split(uevent, "\n") {
		if strings.HasPrefix(line, "DRIVER=") {
			return strings.TrimSpace(strings.TrimPrefix(line, "DRIVER="))
		}
	}
	return ""
}

func readUSBWANSpeed(ifname string) *int {
	base := filepath.Join("/sys/class/net", ifname)
	if v, ok := readIntFile(filepath.Join(base, "speed")); ok && v > 0 {
		return &v
	}
	// RNDIS 网卡通常不提供网卡协商速率，回退到 USB 设备总线速率（如 480 / 5000 Mbps）。
	// 注意不能使用 filepath.Join：它会清理 "device/.." 导致路径变成网卡自身的 speed。
	raw := strings.TrimSpace(readFileString(base + "/device/../speed"))
	if raw != "" {
		if v, err := strconv.Atoi(raw); err == nil && v > 0 {
			return &v
		}
	}
	return nil
}

// readUSBWANConfig 读取 USB_WAN UCI 配置与当前接口状态。
func readUSBWANConfig(netCfg *uciShowConfig) USBWANConfigInfo {
	info := USBWANConfigInfo{
		Supported:    packageInstalled("kmod-usb-net-rndis"),
		Configurable: true,
		Section:      "USB_WAN",
		Ifname:       "usb0",
		Proto:        "dhcp",
		Mode:         "dhcp",
		Link:         "absent",
	}
	if !info.Supported && sysfsExists("/sys/class/net/usb0") {
		// 已经出现 usb0 说明 RNDIS 驱动已加载；仍以包探测为主，这里兼容 apk 发行版。
		info.Supported = true
	}
	name, sec := findUSBWANSection(netCfg)
	if sec != nil {
		info.Section = name
		info.Configured = true
		dev := firstNonEmpty(sec.Opts["device"], sec.Opts["ifname"], "usb0")
		if fields := strings.Fields(dev); len(fields) > 0 {
			dev = fields[0]
		}
		info.Ifname = dev
		info.Proto = strings.ToLower(strings.TrimSpace(sec.Opts["proto"]))
		if info.Proto == "" {
			info.Proto = "dhcp"
		}
		info.Mode = wanModeFromProto(info.Proto)
		info.Auto = uciAutoEnabled(sec)
	} else if sysfsExists("/sys/class/net/usb0") {
		info.Ifname = "usb0"
	}
	if info.Ifname == "" {
		info.Ifname = "usb0"
	}
	base := filepath.Join("/sys/class/net", info.Ifname)
	if sysfsExists(base) {
		info.Present = true
		carrier := strings.TrimSpace(readFileString(filepath.Join(base, "carrier"))) == "1"
		oper := strings.ToLower(strings.TrimSpace(readFileString(filepath.Join(base, "operstate"))))
		if carrier || oper == "up" {
			info.Link = "up"
		} else {
			info.Link = "down"
		}
		info.Driver = readUSBWANDriver(info.Ifname)
	}
	return info
}

func uciOptInt(sec *uciShowSection, key string) int {
	if sec == nil {
		return 0
	}
	v, _ := strconv.Atoi(strings.TrimSpace(sec.Opts[key]))
	return v
}

func uciOptBool(sec *uciShowSection, key string) bool {
	if sec == nil {
		return false
	}
	return parseUCITrue(strings.TrimSpace(sec.Opts[key]))
}

func deriveNetFeatures(firewallCfg, turboCfg *uciShowConfig, usbSupported, flowSupported, fullconeSupported bool, tcpCC string, tcpAvailable []string) NetFeatureInfo {
	fwDefaults := findDefaultsSection(firewallCfg)
	turbo := findTurboACCConfig(turboCfg)

	info := NetFeatureInfo{
		USBWANSupported:         usbSupported,
		FlowOffloadingSupported: flowSupported,
		FullconeSupported:       fullconeSupported,
		TCPCongestionControl:    strings.ToLower(strings.TrimSpace(tcpCC)),
		TCPAvailable:            make([]string, 0, len(tcpAvailable)),
	}
	seen := map[string]bool{}
	for _, item := range tcpAvailable {
		item = strings.ToLower(strings.TrimSpace(item))
		if item == "" || seen[item] {
			continue
		}
		seen[item] = true
		info.TCPAvailable = append(info.TCPAvailable, item)
	}
	sort.Strings(info.TCPAvailable)
	info.RenoSupported = seen["reno"]

	fastpath := strings.ToLower(strings.TrimSpace(func() string {
		if turbo != nil {
			return turbo.Opts["fastpath"]
		}
		return ""
	}()))
	// 快速转发引擎
	info.FlowOffloadingEnabled = uciOptBool(fwDefaults, "flow_offloading") || uciOptBool(fwDefaults, "flow_offloading_hw")
	info.FlowOffloadingHW = uciOptBool(fwDefaults, "flow_offloading_hw")
	if fastpath == "flow_offloading" {
		if turbo != nil && turbo.Opts["set"] == "0" {
			info.FlowOffloadingEnabled = false
		} else if fwDefaults == nil || (fwDefaults.Opts["flow_offloading"] == "" && fwDefaults.Opts["flow_offloading_hw"] == "") {
			info.FlowOffloadingEnabled = true
		}
		if parseUCITrue(strings.TrimSpace(turbo.Opts["fastpath_fo_hw"])) {
			info.FlowOffloadingHW = true
		}
	} else if fastpath != "" && fastpath != "disabled" && fastpath != "flow_offloading" {
		// 如 mediatek_hnat / fast_classifier / shortcut_fe_cm，作为当前快速转发引擎展示。
		info.FastpathEngine = fastpath
		if fwDefaults == nil || (fwDefaults.Opts["flow_offloading"] == "" && fwDefaults.Opts["flow_offloading_hw"] == "") {
			info.FlowOffloadingEnabled = turbo != nil && turbo.Opts["set"] != "0"
		}
	}
	if info.FastpathEngine == "" {
		if info.FlowOffloadingEnabled {
			if info.FlowOffloadingHW {
				info.FastpathEngine = "flow_offloading_hw"
			} else {
				info.FastpathEngine = "flow_offloading"
			}
		} else if sysfsExists("/sys/module/mtkhnat") {
			info.FastpathEngine = "mediatek_hnat"
		} else if fastpath == "disabled" {
			info.FastpathEngine = "disabled"
		}
	}
	if info.FlowOffloadingEnabled && (info.FastpathEngine == "" || info.FastpathEngine == "disabled") {
		info.FastpathEngine = "flow_offloading"
	}

	// 全锥形 NAT（0=关闭，1=xt_FULLCONENAT，2=Boardcom fullcone）
	mode := -1
	if fwDefaults != nil {
		if raw, ok := fwDefaults.Opts["fullcone"]; ok && strings.TrimSpace(raw) != "" {
			if n, err := strconv.Atoi(strings.TrimSpace(raw)); err == nil {
				mode = n
			}
		}
	}
	if mode < 0 && turbo != nil {
		if raw, ok := turbo.Opts["fullcone"]; ok && strings.TrimSpace(raw) != "" {
			if n, err := strconv.Atoi(strings.TrimSpace(raw)); err == nil {
				mode = n
			}
		}
	}
	if mode < 0 {
		mode = 0
	}
	info.FullconeMode = mode
	switch mode {
	case 2:
		info.FullconeName = "Boardcom Fullcone"
	case 1:
		info.FullconeName = "xt_FULLCONENAT"
	}
	if mode > 0 {
		info.FullconeSupported = true
	}
	return info
}

func collectNetFeatures(netCfg *uciShowConfig) NetFeatureInfo {
	usbSupported := packageInstalled("kmod-usb-net-rndis") || sysfsExists("/sys/class/net/usb0")
	fwCfg, _ := loadUCIShow("firewall")
	turboCfg, _ := loadUCIShow("turboacc")
	fwDefaults := findDefaultsSection(fwCfg)
	turbo := findTurboACCConfig(turboCfg)

	flowSupported := sysfsExists("/sys/module/nf_flow_table") ||
		packageInstalled("kmod-nf-flow") ||
		(fwDefaults != nil && (fwDefaults.Opts["flow_offloading"] != "" || fwDefaults.Opts["flow_offloading_hw"] != "")) ||
		(turbo != nil && turbo.Opts["fastpath"] != "")
	fullconeSupported := packageInstalled("kmod-ipt-fullconenat") ||
		packageInstalled("iptables-mod-fullconenat") ||
		sysfsExists("/sys/module/xt_FULLCONENAT") ||
		(fwDefaults != nil && fwDefaults.Opts["fullcone"] != "") ||
		(turbo != nil && turbo.Opts["fullcone"] != "")
	tcpCC := strings.TrimSpace(readFileString("/proc/sys/net/ipv4/tcp_congestion_control"))
	tcpAvail := strings.Fields(readFileString("/proc/sys/net/ipv4/tcp_available_congestion_control"))
	if len(tcpAvail) == 0 && tcpCC != "" {
		tcpAvail = []string{tcpCC}
	}
	return deriveNetFeatures(fwCfg, turboCfg, usbSupported, flowSupported, fullconeSupported, tcpCC, tcpAvail)
}

// detectUSBWANPortDevice 返回应纳入端口统计的 USB_WAN 设备名。
func detectUSBWANPortDevice(netCfg *uciShowConfig, ifaces map[string]any) string {
	_, sec := findUSBWANSection(netCfg)
	if sec != nil {
		dev := firstNonEmpty(sec.Opts["device"], sec.Opts["ifname"])
		if fields := strings.Fields(dev); len(fields) > 0 && isUSBNetName(fields[0]) {
			return fields[0]
		}
	}
	if it, ok := ifaces["USB_WAN"]; ok {
		if m, ok := it.(map[string]any); ok {
			if dev := firstNonEmpty(asString(m["l3_device"]), asString(m["device"])); isUSBNetName(dev) {
				return dev
			}
		}
	}
	// 扫描 ubus dump 中的任意 usbN 接口
	names := make([]string, 0, len(ifaces))
	for n := range ifaces {
		names = append(names, n)
	}
	sort.Strings(names)
	for _, n := range names {
		if it, ok := ifaces[n].(map[string]any); ok {
			if dev := firstNonEmpty(asString(it["l3_device"]), asString(it["device"])); isUSBNetName(dev) {
				return dev
			}
		}
	}
	if sysfsExists("/sys/class/net/usb0") {
		return "usb0"
	}
	return ""
}

func asString(v any) string {
	if s, ok := v.(string); ok {
		return strings.TrimSpace(s)
	}
	return ""
}
