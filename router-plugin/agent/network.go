package main

import (
	"encoding/binary"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// ---------- 数据结构 ----------

type WANConfigInfo struct {
	Section     string   `json:"section"`
	Ifname      string   `json:"ifname"`
	Proto       string   `json:"proto"`
	Mode        string   `json:"mode"`
	Auto        bool     `json:"auto"`
	Username    string   `json:"username"`
	HasPassword bool     `json:"has_password"`
	IPAddr      string   `json:"ipaddr"`
	Netmask     string   `json:"netmask"`
	Gateway     string   `json:"gateway"`
	DNS         []string `json:"dns"`
}

type LANConfigInfo struct {
	Section       string `json:"section"`
	Ifname        string `json:"ifname"`
	IPAddr        string `json:"ipaddr"`
	Netmask       string `json:"netmask"`
	DHCPAvailable bool   `json:"dhcp_available"`
	DHCPEnabled   bool   `json:"dhcp_enabled"`
	DHCPStart     int    `json:"dhcp_start"`
	DHCPLimit     int    `json:"dhcp_limit"`
	DHCPStartIP   string `json:"dhcp_start_ip"`
	DHCPEndIP     string `json:"dhcp_end_ip"`
	LeaseTime     string `json:"leasetime"`
}

type DNSConfigInfo struct {
	Section string   `json:"section"`
	Servers []string `json:"servers"`
}

type NetworkConfigInfo struct {
	WAN      WANConfigInfo    `json:"wan"`
	USBWAN   USBWANConfigInfo `json:"usb_wan"`
	LAN      LANConfigInfo    `json:"lan"`
	DNS      DNSConfigInfo    `json:"dns"`
	Features NetFeatureInfo   `json:"features"`
}

// ---------- 读取配置 ----------

func loadUCIShow(name string) (*uciShowConfig, error) {
	out, errOut, err := runCommand(4*time.Second, "uci", "-q", "show", name)
	if err != nil {
		return nil, fmt.Errorf("读取 %s 配置失败: %v %s", name, err, truncate(errOut, 120))
	}
	return parseUCIShow(out), nil
}

func findWANSection(cfg *uciShowConfig) (string, *uciShowSection) {
	if cfg == nil {
		return "wan", nil
	}
	if sec := cfg.Secs["wan"]; sec != nil && sec.Type == "interface" {
		return "wan", sec
	}
	for _, name := range cfg.Order {
		sec := cfg.Secs[name]
		if sec == nil || sec.Type != "interface" {
			continue
		}
		if name == "wan6" || strings.HasPrefix(name, "wan6") {
			continue
		}
		if strings.Contains(name, "wan") {
			return name, sec
		}
		if strings.TrimSpace(sec.Opts["ifname"]) == "wan" || strings.TrimSpace(sec.Opts["device"]) == "wan" {
			return name, sec
		}
	}
	return "wan", nil
}

func findLANSection(cfg *uciShowConfig) (string, *uciShowSection) {
	if cfg == nil {
		return "lan", nil
	}
	if sec := cfg.Secs["lan"]; sec != nil && sec.Type == "interface" {
		return "lan", sec
	}
	for _, name := range cfg.Order {
		sec := cfg.Secs[name]
		if sec == nil || sec.Type != "interface" {
			continue
		}
		if strings.TrimSpace(sec.Opts["ipaddr"]) != "" && strings.Contains(strings.TrimSpace(sec.Opts["ifname"]), "lan") {
			return name, sec
		}
	}
	return "lan", nil
}

func findDHCPSection(cfg *uciShowConfig, ifaceName string) (string, *uciShowSection) {
	if cfg == nil {
		return "", nil
	}
	if sec := cfg.Secs[ifaceName]; sec != nil && sec.Type == "dhcp" {
		return ifaceName, sec
	}
	for _, name := range cfg.Order {
		sec := cfg.Secs[name]
		if sec == nil || sec.Type != "dhcp" {
			continue
		}
		if strings.TrimSpace(sec.Opts["interface"]) == ifaceName {
			return name, sec
		}
	}
	return "", nil
}

func findDnsmasqSection(cfg *uciShowConfig) (string, *uciShowSection) {
	if cfg == nil {
		return "", nil
	}
	for _, name := range cfg.Order {
		sec := cfg.Secs[name]
		if sec != nil && sec.Type == "dnsmasq" {
			return name, sec
		}
	}
	return "", nil
}

func wanModeFromProto(proto string) string {
	switch strings.ToLower(strings.TrimSpace(proto)) {
	case "pppoe":
		return "pppoe"
	case "dhcp":
		return "dhcp"
	case "static":
		return "static"
	case "none":
		return "ap"
	default:
		return strings.ToLower(strings.TrimSpace(proto))
	}
}

func normalizeWANMode(raw string) string {
	raw = strings.ToLower(strings.TrimSpace(raw))
	raw = strings.NewReplacer("-", "_", " ", "_", "/", "_").Replace(raw)
	for strings.Contains(raw, "__") {
		raw = strings.ReplaceAll(raw, "__", "_")
	}
	raw = strings.Trim(raw, "_")
	switch raw {
	case "pppoe", "ppp":
		return "pppoe"
	case "dhcp", "dynamic":
		return "dhcp"
	case "ap":
		return "ap"
	case "static", "static_ip", "staticip":
		return "static"
	case "usb_wan", "usbwan", "usb":
		return "usb_wan"
	default:
		return ""
	}
}

func protoFromWANMode(mode string) string {
	switch mode {
	case "pppoe":
		return "pppoe"
	case "dhcp":
		return "dhcp"
	case "static":
		return "static"
	case "ap":
		return "none"
	case "usb_wan":
		return "dhcp"
	default:
		return ""
	}
}

func readNetworkConfig() (*NetworkConfigInfo, error) {
	if isMerlinPlatform() {
		return readMerlinNetworkConfig(), nil
	}
	netCfg, err := loadUCIShow("network")
	if err != nil {
		return nil, err
	}
	dhcpCfg, err := loadUCIShow("dhcp")
	if err != nil {
		return nil, err
	}

	info := &NetworkConfigInfo{}
	info.Features = collectNetFeatures(netCfg)
	info.USBWAN = readUSBWANConfig(netCfg)
	// WAN
	wanName, wanSec := findWANSection(netCfg)
	wan := WANConfigInfo{Section: wanName, DNS: make([]string, 0), Auto: uciAutoEnabled(wanSec)}
	if wanSec != nil {
		wan.Ifname = firstNonEmpty(wanSec.Opts["ifname"], wanSec.Opts["device"])
		wan.Proto = strings.ToLower(strings.TrimSpace(wanSec.Opts["proto"]))
		wan.Mode = wanModeFromProto(wan.Proto)
		wan.Username = wanSec.Opts["username"]
		wan.HasPassword = strings.TrimSpace(wanSec.Opts["password"]) != ""
		wan.IPAddr = wanSec.Opts["ipaddr"]
		wan.Netmask = wanSec.Opts["netmask"]
		wan.Gateway = wanSec.Opts["gateway"]
		for _, s := range strings.Fields(wanSec.Opts["dns"]) {
			if s = strings.TrimSpace(s); s != "" {
				wan.DNS = append(wan.DNS, s)
			}
		}
	} else {
		wan.Proto = "none"
		wan.Mode = "ap"
	}
	// 若 USB_WAN 已启用且主 WAN 已停用（auto=0），对外展示当前生效的 WAN 为 USB_WAN。
	if info.USBWAN.Configured && info.USBWAN.Auto && !wan.Auto {
		effective := WANConfigInfo{
			Section: info.USBWAN.Section,
			Ifname:  info.USBWAN.Ifname,
			Proto:   info.USBWAN.Proto,
			Mode:    "usb_wan",
			Auto:    true,
			DNS:     make([]string, 0),
		}
		if _, usbSec := findUSBWANSection(netCfg); usbSec != nil {
			effective.IPAddr = usbSec.Opts["ipaddr"]
			effective.Netmask = usbSec.Opts["netmask"]
			effective.Gateway = usbSec.Opts["gateway"]
		}
		if out, _, err := runCommand(2*time.Second, "ubus", "call", "network.interface", "dump"); err == nil && out != "" {
			if parsed, err := parseInterfaceDump([]byte(out)); err == nil {
				if it, ok := parsed[info.USBWAN.Section].(map[string]any); ok {
					ip, _, _, gw, _, _, _ := extractInterfaceInfo(it)
					if ip != "" {
						effective.IPAddr = ip
					}
					if gw != "" {
						effective.Gateway = gw
					}
				}
			}
		}
		wan = effective
	}
	info.WAN = wan

	// LAN
	lanName, lanSec := findLANSection(netCfg)
	lan := LANConfigInfo{Section: lanName, LeaseTime: ""}
	if lanSec != nil {
		lan.Ifname = firstNonEmpty(lanSec.Opts["ifname"], lanSec.Opts["device"])
		lan.IPAddr = lanSec.Opts["ipaddr"]
		lan.Netmask = lanSec.Opts["netmask"]
	} else {
		lan.IPAddr = "192.168.1.1"
		lan.Netmask = "255.255.255.0"
	}
	dhcpName, dhcpSec := findDHCPSection(dhcpCfg, "lan")
	if dhcpSec != nil {
		lan.DHCPAvailable = true
		ignore := strings.ToLower(strings.TrimSpace(dhcpSec.Opts["ignore"]))
		lan.DHCPEnabled = !parseUCITrue(ignore)
		start, _ := strconv.Atoi(strings.TrimSpace(dhcpSec.Opts["start"]))
		limit, _ := strconv.Atoi(strings.TrimSpace(dhcpSec.Opts["limit"]))
		if start <= 0 {
			start = 100
		}
		if limit <= 0 {
			limit = 150
		}
		lan.DHCPStart = start
		lan.DHCPLimit = limit
		lan.LeaseTime = dhcpSec.Opts["leasetime"]
		if sub, ok := newIPv4Subnet(lan.IPAddr, lan.Netmask); ok {
			if ip, ok := ipFromOffset(sub, start); ok {
				lan.DHCPStartIP = ip
			}
			if ip, ok := ipFromOffset(sub, start+limit-1); ok {
				lan.DHCPEndIP = ip
			}
		}
	} else {
		_ = dhcpName
		lan.DHCPEnabled = false
		lan.DHCPStart = 100
		lan.DHCPLimit = 150
	}
	info.LAN = lan

	// DNS（dnsmasq 自定义上游服务器）
	dns := DNSConfigInfo{Servers: make([]string, 0)}
	if dnsName, dnsSec := findDnsmasqSection(dhcpCfg); dnsSec != nil {
		dns.Section = dnsName
		for _, s := range strings.Fields(dnsSec.Opts["server"]) {
			if s = strings.TrimSpace(s); s != "" {
				dns.Servers = append(dns.Servers, s)
			}
		}
	}
	info.DNS = dns
	return info, nil
}

func (s *Server) handleNetwork(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "code": "method_not_allowed", "error": "只支持 GET"})
		return
	}
	info, err := readNetworkConfig()
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "code": "network_read_failed", "error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":       true,
		"wan":      info.WAN,
		"usb_wan":  info.USBWAN,
		"lan":      info.LAN,
		"dns":      info.DNS,
		"features": info.Features,
	})
}

// ---------- IPv4 / DNS 校验工具 ----------

type ipv4Subnet struct {
	IP        uint32
	Network   uint32
	Broadcast uint32
	Mask      uint32
	Prefix    int
}

func parseIPv4Uint(raw string) (uint32, net.IP, bool) {
	ip := net.ParseIP(strings.TrimSpace(raw))
	if ip == nil {
		return 0, nil, false
	}
	v4 := ip.To4()
	if v4 == nil {
		return 0, nil, false
	}
	return binary.BigEndian.Uint32(v4), v4, true
}

func parseIPv4MaskUint(raw string) (uint32, int, bool) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 0, 0, false
	}
	// 也支持前缀长度（例如 /24 或 24）作为掩码输入。
	if strings.HasPrefix(raw, "/") {
		raw = raw[1:]
	}
	if n, err := strconv.Atoi(raw); err == nil {
		if n < 1 || n > 30 {
			return 0, 0, false
		}
		mask := net.CIDRMask(n, 32)
		return binary.BigEndian.Uint32(mask), n, true
	}
	ip := net.ParseIP(raw)
	if ip == nil {
		return 0, 0, false
	}
	v4 := ip.To4()
	if v4 == nil {
		return 0, 0, false
	}
	ones, bits := net.IPMask(v4).Size()
	if bits != 32 || ones < 1 || ones > 30 {
		return 0, 0, false
	}
	return binary.BigEndian.Uint32(v4), ones, true
}

func newIPv4Subnet(ipRaw, maskRaw string) (ipv4Subnet, bool) {
	ip, _, ok := parseIPv4Uint(ipRaw)
	if !ok {
		return ipv4Subnet{}, false
	}
	mask, prefix, ok := parseIPv4MaskUint(maskRaw)
	if !ok {
		return ipv4Subnet{}, false
	}
	network := ip & mask
	broadcast := network | ^mask
	return ipv4Subnet{IP: ip, Network: network, Broadcast: broadcast, Mask: mask, Prefix: prefix}, true
}

func uint32ToIPv4(v uint32) string {
	buf := make([]byte, 4)
	binary.BigEndian.PutUint32(buf, v)
	return net.IP(buf).String()
}

func ipFromOffset(sub ipv4Subnet, offset int) (string, bool) {
	if offset < 0 {
		return "", false
	}
	v := uint64(sub.Network) + uint64(offset)
	if v > uint64(sub.Broadcast) {
		return "", false
	}
	return uint32ToIPv4(uint32(v)), true
}

func maskStringFromPrefix(prefix int) string {
	return uint32ToIPv4(binary.BigEndian.Uint32(net.CIDRMask(prefix, 32)))
}

func normalizeIPv4(raw string) (string, bool) {
	_, v4, ok := parseIPv4Uint(raw)
	if !ok {
		return "", false
	}
	return v4.String(), true
}

func parseServerListParam(v any) []string {
	var raw []string
	switch t := v.(type) {
	case nil:
		return []string{}
	case string:
		raw = splitListText(t)
	case []string:
		for _, item := range t {
			raw = append(raw, splitListText(item)...)
		}
	case []any:
		for _, item := range t {
			if s, ok := item.(string); ok {
				raw = append(raw, splitListText(s)...)
			} else if item != nil {
				raw = append(raw, splitListText(fmt.Sprintf("%v", item))...)
			}
		}
	case json.Number:
		raw = splitListText(t.String())
	default:
		raw = splitListText(fmt.Sprintf("%v", t))
	}
	return raw
}

func splitListText(s string) []string {
	return strings.FieldsFunc(s, func(r rune) bool {
		switch r {
		case ',', '，', ';', '；', ' ', '\t', '\r', '\n':
			return true
		default:
			return false
		}
	})
}

func normalizeDNSList(raw []string) ([]string, error) {
	seen := map[string]bool{}
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		item = strings.TrimSpace(item)
		if item == "" {
			continue
		}
		ip := net.ParseIP(item)
		if ip == nil {
			return nil, fmt.Errorf("DNS 服务器地址无效：%s", item)
		}
		val := ip.String()
		if !seen[val] {
			seen[val] = true
			out = append(out, val)
		}
	}
	if len(out) > 8 {
		return nil, fmt.Errorf("DNS 服务器最多配置 8 个")
	}
	return out, nil
}

var leaseTimePattern = regexp.MustCompile(`^(?:infinite|[0-9]{1,6}[smhdw]?)$`)

func validateLeaseTime(raw string) (string, bool) {
	raw = strings.ToLower(strings.TrimSpace(raw))
	if raw == "" {
		return "", true
	}
	if !leaseTimePattern.MatchString(raw) {
		return "", false
	}
	return raw, true
}

// ---------- 写操作：WAN ----------

func mergeMap(dst, src map[string]any) map[string]any {
	for k, v := range src {
		dst[k] = v
	}
	return dst
}

func publicUCIChanges(changes []uciChange) []map[string]any {
	out := make([]map[string]any, 0, len(changes))
	for _, ch := range changes {
		if ch.Delete {
			out = append(out, map[string]any{
				"section": ch.Section,
				"option":  ch.Option,
				"action":  "delete",
			})
			continue
		}
		v := ch.Value
		if ch.Secret {
			v = "******"
		}
		out = append(out, map[string]any{
			"section": ch.Section,
			"option":  ch.Option,
			"value":   v,
		})
	}
	return out
}

func appendUCIChange(changes *[]uciChange, sec *uciShowSection, section, option, value string, secret bool) {
	cur := ""
	if sec != nil {
		cur = sec.Opts[option]
	}
	if cur == value && sec != nil {
		return
	}
	*changes = append(*changes, uciChange{Section: section, Option: option, Value: value, Secret: secret})
}

func appendUCIDelete(changes *[]uciChange, sec *uciShowSection, section, option string, secret bool) {
	if sec != nil && strings.TrimSpace(sec.Opts[option]) == "" {
		return
	}
	*changes = append(*changes, uciChange{Section: section, Option: option, Delete: true, Secret: secret})
}

func applyUCIChanges(configName string, changes []uciChange) error {
	for _, ch := range changes {
		if ch.Delete {
			_, _, _ = runCommand(4*time.Second, "uci", "-q", "delete", fmt.Sprintf("%s.%s.%s", configName, ch.Section, ch.Option))
			continue
		}
		arg := fmt.Sprintf("%s.%s.%s=%s", configName, ch.Section, ch.Option, ch.Value)
		if _, errOut, err := runCommand(4*time.Second, "uci", "set", arg); err != nil {
			return fmt.Errorf("uci set %s 失败: %v %s", ch.Option, err, truncate(errOut, 120))
		}
	}
	if _, errOut, err := runCommand(4*time.Second, "uci", "commit", configName); err != nil {
		return fmt.Errorf("uci commit %s 失败: %v %s", configName, err, truncate(errOut, 120))
	}
	return nil
}

// ensureFirewallWANZoneMember 确保 firewall 的 wan 区域 network 列表包含指定接口。
func ensureFirewallWANZoneMember(member string) (bool, error) {
	fwCfg, err := loadUCIShow("firewall")
	if err != nil {
		return false, nil
	}
	for _, name := range fwCfg.Order {
		sec := fwCfg.Secs[name]
		if sec == nil || sec.Type != "zone" || strings.TrimSpace(sec.Opts["name"]) != "wan" {
			continue
		}
		for _, item := range strings.Fields(sec.Opts["network"]) {
			if item == member {
				return false, nil
			}
		}
		if _, errOut, err := runCommand(4*time.Second, "uci", "add_list", fmt.Sprintf("firewall.%s.network=%s", name, member)); err != nil {
			return false, fmt.Errorf("%v %s", err, truncate(errOut, 120))
		}
		if _, errOut, err := runCommand(4*time.Second, "uci", "commit", "firewall"); err != nil {
			return false, fmt.Errorf("%v %s", err, truncate(errOut, 120))
		}
		return true, nil
	}
	return false, nil
}

func reloadNetworkService() (int64, string, error) {
	bin := lookPath("/etc/init.d/network")
	if bin == "" {
		if fileExists("/etc/init.d/network") {
			bin = "/etc/init.d/network"
		} else {
			return 0, "", fmt.Errorf("未找到 /etc/init.d/network")
		}
	}
	start := time.Now()
	out, errOut, err := runCommand(25*time.Second, bin, "reload")
	took := time.Since(start).Milliseconds()
	if err != nil {
		msg := firstNonEmpty(errOut, out)
		if msg != "" {
			return took, out, fmt.Errorf("%v (%s)", err, truncate(msg, 200))
		}
		return took, out, err
	}
	return took, out, nil
}

func actionSetWAN(req ActionRequest) (map[string]any, error) {
	mode := normalizeWANMode(paramString(req.Params, "mode"))
	if mode == "" {
		return nil, httpErr(400, "invalid_mode", "WAN 模式必须是 pppoe / dhcp / ap / static / usb_wan")
	}
	proto := protoFromWANMode(mode)

	netCfg, err := loadUCIShow("network")
	if err != nil {
		return nil, httpErr(500, "uci_failed", err.Error())
	}
	wanName, wanSec := findWANSection(netCfg)
	usbName, usbSec := findUSBWANSection(netCfg)

	// USB_WAN 模式：启用 network.USB_WAN（usb0，DHCP），并停用原以太网 WAN。
	if mode == "usb_wan" {
		if !packageInstalled("kmod-usb-net-rndis") && !sysfsExists("/sys/class/net/usb0") {
			return nil, httpErr(400, "usb_wan_unsupported", "路由器未安装 kmod-usb-net-rndis，无法启用 USB_WAN")
		}
		createUSB := usbSec == nil
		if createUSB {
			usbName = "USB_WAN"
		}
		var usbChanges []uciChange
		appendUCIChange(&usbChanges, usbSec, usbName, "proto", "dhcp", false)
		appendUCIChange(&usbChanges, usbSec, usbName, "device", "usb0", false)
		if usbSec != nil && strings.TrimSpace(usbSec.Opts["ifname"]) != "" {
			appendUCIDelete(&usbChanges, usbSec, usbName, "ifname", false)
		}
		if usbSec != nil && strings.TrimSpace(usbSec.Opts["disabled"]) != "" {
			appendUCIDelete(&usbChanges, usbSec, usbName, "disabled", false)
		}
		appendUCIChange(&usbChanges, usbSec, usbName, "auto", "1", false)
		if wanSec != nil && uciAutoEnabled(wanSec) {
			appendUCIChange(&usbChanges, wanSec, wanName, "auto", "0", false)
		}
		result := map[string]any{
			"mode":        "usb_wan",
			"proto":       "dhcp",
			"usb_section": usbName,
			"usb_device":  "usb0",
		}
		planned := publicUCIChanges(usbChanges)
		if req.DryRun {
			return map[string]any{
				"dry_run":     true,
				"mode":        "usb_wan",
				"proto":       "dhcp",
				"changed":     len(usbChanges) > 0 || createUSB,
				"planned":     planned,
				"usb_section": usbName,
			}, nil
		}
		if createUSB {
			if _, errOut, err := runCommand(4*time.Second, "uci", "set", fmt.Sprintf("network.%s=interface", usbName)); err != nil {
				return nil, httpErr(500, "uci_set_failed", fmt.Sprintf("创建 USB_WAN 接口失败: %v %s", err, truncate(errOut, 120)))
			}
		}
		if err := applyUCIChanges("network", usbChanges); err != nil {
			return nil, httpErr(500, "uci_set_failed", err.Error())
		}
		fwChanged, fwErr := ensureFirewallWANZoneMember(usbName)
		took, out, err := reloadNetworkService()
		if err != nil {
			return nil, httpErr(500, "network_reload_failed", "配置已提交但 network reload 失败: "+err.Error()+"; 请检查 /etc/config/network")
		}
		if fwChanged {
			_, _, _ = runCommand(15*time.Second, "/etc/init.d/firewall", "reload")
		}
		mergeMap(result, map[string]any{
			"accepted":         true,
			"changed":          true,
			"reloaded":         true,
			"firewall_changed": fwChanged,
			"changes":          planned,
			"took_ms":          took,
			"output":           truncate(out, 200),
		})
		if fwErr != nil {
			result["firewall_note"] = "WAN 防火墙区域自动加入 USB_WAN 失败：" + fwErr.Error()
		}
		return result, nil
	}

	createSection := wanSec == nil
	if createSection {
		wanName = "wan"
	}

	var changes []uciChange
	appendUCIChange(&changes, wanSec, wanName, "proto", proto, false)
	if createSection {
		// 新 section 会在写入前创建，ifname 默认 wan。
		changes = append(changes, uciChange{Section: wanName, Option: "ifname", Value: "wan"})
	}

	result := map[string]any{
		"mode":  mode,
		"proto": proto,
	}

	switch mode {
	case "pppoe":
		username := strings.TrimSpace(paramString(req.Params, "username"))
		if _, has := req.Params["username"]; !has && wanSec != nil {
			username = strings.TrimSpace(wanSec.Opts["username"])
		}
		if username == "" {
			return nil, httpErr(400, "invalid_username", "PPPoE 账号不能为空")
		}
		if len(username) > 128 || strings.ContainsAny(username, "\r\n\x00") {
			return nil, httpErr(400, "invalid_username", "PPPoE 账号格式无效（最长 128 字符，不能包含换行）")
		}
		password := paramString(req.Params, "password")
		if strings.ContainsAny(password, "\r\n\x00") {
			return nil, httpErr(400, "invalid_password", "PPPoE 密码不能包含控制字符")
		}
		if password == "" {
			existing := ""
			if wanSec != nil {
				existing = strings.TrimSpace(wanSec.Opts["password"])
			}
			if existing == "" {
				return nil, httpErr(400, "invalid_password", "首次设置 PPPoE 需要填写密码")
			}
		} else if len(password) > 128 {
			return nil, httpErr(400, "invalid_password", "PPPoE 密码不能超过 128 个字符")
		}
		appendUCIChange(&changes, wanSec, wanName, "username", username, false)
		if password != "" {
			changes = append(changes, uciChange{Section: wanName, Option: "password", Value: password, Secret: true})
		}
		result["username"] = username
	case "dhcp":
		// 动态获取，无需额外参数。
	case "ap":
		// AP 模式：关闭 WAN 口上网协议（proto=none）。
	case "static":
		ipRaw := strings.TrimSpace(paramString(req.Params, "ipaddr"))
		ip, ipv4, ok := parseIPv4Uint(ipRaw)
		if !ok {
			return nil, httpErr(400, "invalid_ip", "静态 IP 的 WAN IP 地址格式无效（例：192.168.10.2）")
		}
		_ = ip
		maskRaw := strings.TrimSpace(paramString(req.Params, "netmask"))
		mask, prefix, ok := parseIPv4MaskUint(maskRaw)
		if !ok {
			return nil, httpErr(400, "invalid_netmask", "子网掩码格式无效（例：255.255.255.0 或 24）")
		}
		sub := ipv4Subnet{IP: ip, Network: ip & mask, Broadcast: (ip & mask) | ^mask, Mask: mask, Prefix: prefix}
		if ip <= sub.Network || ip >= sub.Broadcast {
			return nil, httpErr(400, "invalid_ip", "静态 WAN IP 不能是网络地址或广播地址")
		}
		gwRaw := strings.TrimSpace(paramString(req.Params, "gateway"))
		gw, _, ok := parseIPv4Uint(gwRaw)
		if !ok {
			return nil, httpErr(400, "invalid_gateway", "默认网关格式无效（例：192.168.10.1）")
		}
		if gw < sub.Network || gw > sub.Broadcast || gw == ip || gw == sub.Network || gw == sub.Broadcast {
			return nil, httpErr(400, "invalid_gateway", "默认网关必须与 WAN IP 在同一子网内且不能是网络/广播地址")
		}
		appendUCIChange(&changes, wanSec, wanName, "ipaddr", ipv4.String(), false)
		appendUCIChange(&changes, wanSec, wanName, "netmask", maskStringFromPrefix(sub.Prefix), false)
		appendUCIChange(&changes, wanSec, wanName, "gateway", uint32ToIPv4(gw), false)
		if dnsVal, has := req.Params["dns_servers"]; has {
			servers, err := normalizeDNSList(parseServerListParam(dnsVal))
			if err != nil {
				return nil, httpErr(400, "invalid_dns", err.Error())
			}
			if len(servers) == 0 {
				appendUCIDelete(&changes, wanSec, wanName, "dns", false)
			} else {
				appendUCIChange(&changes, wanSec, wanName, "dns", strings.Join(servers, " "), false)
			}
			result["dns"] = servers
		}
		result["ipaddr"] = ipv4.String()
		result["netmask"] = maskStringFromPrefix(sub.Prefix)
		result["gateway"] = uint32ToIPv4(gw)
	}

	// 切回以太网 WAN 模式时恢复主 WAN，并停用 USB_WAN，避免双默认路由冲突。
	if wanSec != nil && !uciAutoEnabled(wanSec) {
		appendUCIChange(&changes, wanSec, wanName, "auto", "1", false)
	}
	if usbSec != nil && uciAutoEnabled(usbSec) {
		appendUCIChange(&changes, usbSec, usbName, "auto", "0", false)
	}

	planned := publicUCIChanges(changes)
	if req.DryRun {
		return map[string]any{
			"dry_run": true,
			"mode":    mode,
			"proto":   proto,
			"changed": len(changes) > 0,
			"planned": planned,
		}, nil
	}
	if len(changes) == 0 {
		mergeMap(result, map[string]any{"accepted": true, "changed": false, "reloaded": false, "changes": planned})
		return result, nil
	}
	if createSection {
		if _, errOut, err := runCommand(4*time.Second, "uci", "set", fmt.Sprintf("network.%s=interface", wanName)); err != nil {
			return nil, httpErr(500, "uci_set_failed", fmt.Sprintf("创建 WAN 接口失败: %v %s", err, truncate(errOut, 120)))
		}
		if _, errOut, err := runCommand(4*time.Second, "uci", "set", fmt.Sprintf("network.%s.ifname=wan", wanName)); err != nil {
			return nil, httpErr(500, "uci_set_failed", fmt.Sprintf("设置 WAN 接口 ifname 失败: %v %s", err, truncate(errOut, 120)))
		}
		// 已手动设置 ifname，移除 changes 中的重复项避免重复 set
		filtered := changes[:0]
		for _, ch := range changes {
			if ch.Option == "ifname" {
				continue
			}
			filtered = append(filtered, ch)
		}
		changes = filtered
	}
	if err := applyUCIChanges("network", changes); err != nil {
		return nil, httpErr(500, "uci_set_failed", err.Error())
	}
	took, out, err := reloadNetworkService()
	if err != nil {
		return nil, httpErr(500, "network_reload_failed", "配置已提交但 network reload 失败: "+err.Error()+"; 请检查 /etc/config/network")
	}
	mergeMap(result, map[string]any{
		"accepted": true,
		"changed":  true,
		"reloaded": true,
		"changes":  planned,
		"took_ms":  took,
		"output":   truncate(out, 200),
	})
	return result, nil
}

// ---------- 写操作：LAN / DHCP / DNS ----------

func actionSetLAN(req ActionRequest) (map[string]any, error) {
	netCfg, err := loadUCIShow("network")
	if err != nil {
		return nil, httpErr(500, "uci_failed", err.Error())
	}
	dhcpCfg, err := loadUCIShow("dhcp")
	if err != nil {
		return nil, httpErr(500, "uci_failed", err.Error())
	}

	lanName, lanSec := findLANSection(netCfg)
	if lanSec == nil {
		return nil, httpErr(400, "lan_not_found", "未找到 LAN 接口配置（/etc/config/network 中的 lan）")
	}

	oldIP := strings.TrimSpace(lanSec.Opts["ipaddr"])
	oldMask := strings.TrimSpace(lanSec.Opts["netmask"])
	finalIP := oldIP
	finalMask := oldMask
	if _, has := req.Params["ipaddr"]; has {
		rawIP := strings.TrimSpace(paramString(req.Params, "ipaddr"))
		if strings.Contains(rawIP, "/") {
			parts := strings.SplitN(rawIP, "/", 2)
			rawIP = strings.TrimSpace(parts[0])
			if _, hasMask := req.Params["netmask"]; !hasMask || strings.TrimSpace(paramString(req.Params, "netmask")) == "" {
				if mask, _, ok := parseIPv4MaskUint(parts[1]); ok {
					finalMask = maskStringFromPrefix(maskPrefix(mask))
				} else {
					return nil, httpErr(400, "invalid_netmask", "LAN 子网掩码格式无效（例：255.255.255.0 或 24）")
				}
			}
		}
		ipStr, ok := normalizeIPv4(rawIP)
		if !ok {
			return nil, httpErr(400, "invalid_ip", "LAN IP 地址格式无效（例：192.168.1.1）")
		}
		finalIP = ipStr
	}
	if _, has := req.Params["netmask"]; has {
		rawMask := strings.TrimSpace(paramString(req.Params, "netmask"))
		if rawMask != "" {
			mask, prefix, ok := parseIPv4MaskUint(rawMask)
			if !ok {
				return nil, httpErr(400, "invalid_netmask", "LAN 子网掩码格式无效（例：255.255.255.0 或 24）")
			}
			_ = mask
			finalMask = maskStringFromPrefix(prefix)
		}
	}
	sub, ok := newIPv4Subnet(finalIP, finalMask)
	if !ok {
		return nil, httpErr(400, "invalid_lan", "LAN IP 或子网掩码无效")
	}
	if sub.IP <= sub.Network || sub.IP >= sub.Broadcast {
		return nil, httpErr(400, "invalid_ip", "LAN 地址不能是网络地址或广播地址")
	}
	if sub.Prefix > 30 {
		return nil, httpErr(400, "invalid_netmask", "LAN 子网掩码不能大于 /30")
	}

	// DHCP 配置
	dhcpName, dhcpSec := findDHCPSection(dhcpCfg, "lan")
	createDHCP := dhcpSec == nil
	if createDHCP {
		dhcpName = "lan"
	}
	finalEnabled := true
	finalStart := 100
	finalLimit := 150
	finalLease := ""
	if dhcpSec != nil {
		finalEnabled = !parseUCITrue(dhcpSec.Opts["ignore"])
		if n, err := strconv.Atoi(strings.TrimSpace(dhcpSec.Opts["start"])); err == nil && n > 0 {
			finalStart = n
		}
		if n, err := strconv.Atoi(strings.TrimSpace(dhcpSec.Opts["limit"])); err == nil && n > 0 {
			finalLimit = n
		}
		finalLease = dhcpSec.Opts["leasetime"]
	}
	if _, has := req.Params["dhcp_enabled"]; has {
		finalEnabled = jsonBool(req.Params["dhcp_enabled"])
	}
	if _, hasStart := req.Params["dhcp_start"]; hasStart {
		startRaw := strings.TrimSpace(paramString(req.Params, "dhcp_start"))
		endRaw := strings.TrimSpace(paramString(req.Params, "dhcp_end"))
		if endRaw == "" {
			return nil, httpErr(400, "invalid_dhcp_range", "设置 DHCP 网段时必须同时提供起始 IP 与结束 IP")
		}
		startU, startIP, ok := parseIPv4Uint(startRaw)
		if !ok {
			return nil, httpErr(400, "invalid_dhcp_range", "DHCP 起始 IP 格式无效（例：192.168.1.100）")
		}
		endU, endIP, ok := parseIPv4Uint(endRaw)
		if !ok {
			return nil, httpErr(400, "invalid_dhcp_range", "DHCP 结束 IP 格式无效（例：192.168.1.249）")
		}
		_ = startIP
		_ = endIP
		if startU < sub.Network || startU > sub.Broadcast || endU < sub.Network || endU > sub.Broadcast {
			return nil, httpErr(400, "invalid_dhcp_range", "DHCP 网段必须在 LAN 子网内")
		}
		if startU <= sub.Network || startU >= sub.Broadcast || endU <= sub.Network || endU >= sub.Broadcast {
			return nil, httpErr(400, "invalid_dhcp_range", "DHCP 起始/结束地址不能是网络地址或广播地址")
		}
		if endU < startU {
			return nil, httpErr(400, "invalid_dhcp_range", "DHCP 结束地址不能小于起始地址")
		}
		if sub.IP >= startU && sub.IP <= endU {
			return nil, httpErr(400, "invalid_dhcp_range", "DHCP 网段不能包含 LAN 地址")
		}
		finalStart = int(startU - sub.Network)
		finalLimit = int(endU-startU) + 1
		if finalStart < 1 || finalStart+finalLimit > 255 {
			return nil, httpErr(400, "invalid_dhcp_range", "DHCP 地址池过大或起始偏移超出限制")
		}
	} else if _, hasEnd := req.Params["dhcp_end"]; hasEnd {
		return nil, httpErr(400, "invalid_dhcp_range", "设置 DHCP 网段时必须同时提供起始 IP 与结束 IP")
	}
	// 校验最终 DHCP 池（即使只改 LAN 地址也要保证旧地址池仍在新子网内）。
	if finalStart < 1 || finalLimit < 1 {
		return nil, httpErr(400, "invalid_dhcp_range", "DHCP 起始偏移与地址数量必须大于 0")
	}
	poolStart := uint64(sub.Network) + uint64(finalStart)
	poolEnd := poolStart + uint64(finalLimit) - 1
	if finalStart+finalLimit > 255 || poolEnd >= uint64(sub.Broadcast) {
		return nil, httpErr(400, "invalid_dhcp_range", "DHCP 网段超出 LAN 子网范围，请同时调整 DHCP 起始/结束地址")
	}
	if uint64(sub.IP) >= poolStart && uint64(sub.IP) <= poolEnd {
		return nil, httpErr(400, "invalid_dhcp_range", "DHCP 网段不能包含 LAN 地址")
	}
	if _, has := req.Params["leasetime"]; has {
		lt, ok := validateLeaseTime(paramString(req.Params, "leasetime"))
		if !ok {
			return nil, httpErr(400, "invalid_leasetime", "DHCP 租期格式无效（例：12h / 1d / infinite）")
		}
		finalLease = lt
	}

	// DNS 列表
	dnsName, dnsSec := findDnsmasqSection(dhcpCfg)
	createDnsmasq := dnsSec == nil
	if createDnsmasq {
		// 不存在时创建命名 section，避免依赖匿名 section 编号。
		dnsName = "dnsmasq"
	}
	dnsTouched := false
	var finalDNS []string
	if val, has := req.Params["dns_servers"]; has {
		servers, err := normalizeDNSList(parseServerListParam(val))
		if err != nil {
			return nil, httpErr(400, "invalid_dns", err.Error())
		}
		finalDNS = servers
		dnsTouched = true
	} else if dnsSec != nil {
		for _, s := range strings.Fields(dnsSec.Opts["server"]) {
			if s = strings.TrimSpace(s); s != "" {
				finalDNS = append(finalDNS, s)
			}
		}
	}

	var netChanges []uciChange
	var dhcpChanges []uciChange
	netChanged := false
	dnsChanged := false

	if finalIP != oldIP {
		appendUCIChange(&netChanges, lanSec, lanName, "ipaddr", finalIP, false)
	}
	if finalMask != oldMask {
		appendUCIChange(&netChanges, lanSec, lanName, "netmask", finalMask, false)
	}
	if strings.ToLower(strings.TrimSpace(lanSec.Opts["proto"])) != "static" && (finalIP != oldIP || finalMask != oldMask) {
		appendUCIChange(&netChanges, lanSec, lanName, "proto", "static", false)
	}
	netChanged = len(netChanges) > 0

	if !createDHCP {
		if finalEnabled {
			if parseUCITrue(dhcpSec.Opts["ignore"]) || strings.TrimSpace(dhcpSec.Opts["ignore"]) == "1" {
				dhcpChanges = append(dhcpChanges, uciChange{Section: dhcpName, Option: "ignore", Value: "0"})
			}
		} else if !parseUCITrue(dhcpSec.Opts["ignore"]) || strings.TrimSpace(dhcpSec.Opts["ignore"]) != "1" {
			dhcpChanges = append(dhcpChanges, uciChange{Section: dhcpName, Option: "ignore", Value: "1"})
		}
		appendUCIChange(&dhcpChanges, dhcpSec, dhcpName, "start", strconv.Itoa(finalStart), false)
		appendUCIChange(&dhcpChanges, dhcpSec, dhcpName, "limit", strconv.Itoa(finalLimit), false)
		if _, has := req.Params["leasetime"]; has && finalLease != "" {
			appendUCIChange(&dhcpChanges, dhcpSec, dhcpName, "leasetime", finalLease, false)
		}
	}
	dhcpChanged := createDHCP || len(dhcpChanges) > 0

	if dnsTouched {
		existing := []string{}
		if dnsSec != nil {
			existing = strings.Fields(dnsSec.Opts["server"])
		}
		if strings.Join(existing, " ") != strings.Join(finalDNS, " ") || createDnsmasq {
			dnsChanged = true
		}
	}

	planned := publicUCIChanges(netChanges)
	planned = append(planned, publicUCIChanges(dhcpChanges)...)
	if createDHCP {
		planned = append(planned, map[string]any{
			"section": dhcpName, "option": "interface", "value": "lan",
		})
	}
	if dnsChanged {
		planned = append(planned, map[string]any{
			"section": dnsName, "option": "server", "values": finalDNS,
		})
	}

	lanResult := map[string]any{
		"ipaddr":         finalIP,
		"netmask":        finalMask,
		"dhcp_enabled":   finalEnabled,
		"dhcp_start":     finalStart,
		"dhcp_limit":     finalLimit,
		"leasetime":      finalLease,
		"dns_servers":    finalDNS,
		"lan_ip_changed": finalIP != oldIP || finalMask != oldMask,
		"old_lan_ip":     oldIP,
		"old_netmask":    oldMask,
	}

	if req.DryRun {
		return map[string]any{
			"dry_run":        true,
			"changed":        netChanged || dhcpChanged || dnsChanged,
			"lan_ip_changed": finalIP != oldIP || finalMask != oldMask,
			"planned":        planned,
			"ipaddr":         finalIP,
			"netmask":        finalMask,
			"dhcp_start":     finalStart,
			"dhcp_limit":     finalLimit,
			"dhcp_enabled":   finalEnabled,
			"dns_servers":    finalDNS,
		}, nil
	}
	if !netChanged && !createDHCP && !dhcpChanged && !dnsChanged {
		mergeMap(lanResult, map[string]any{"accepted": true, "changed": false, "reloaded": false, "changes": planned})
		return lanResult, nil
	}

	// 应用 network 修改
	if netChanged {
		if err := applyUCIChanges("network", netChanges); err != nil {
			return nil, httpErr(500, "uci_set_failed", err.Error())
		}
	}
	// 应用 dhcp 修改
	if createDHCP {
		if _, errOut, err := runCommand(4*time.Second, "uci", "set", fmt.Sprintf("dhcp.%s=dhcp", dhcpName)); err != nil {
			return nil, httpErr(500, "uci_set_failed", fmt.Sprintf("创建 LAN DHCP 配置失败: %v %s", err, truncate(errOut, 120)))
		}
		if _, errOut, err := runCommand(4*time.Second, "uci", "set", fmt.Sprintf("dhcp.%s.interface=lan", dhcpName)); err != nil {
			return nil, httpErr(500, "uci_set_failed", fmt.Sprintf("设置 DHCP 接口失败: %v %s", err, truncate(errOut, 120)))
		}
	}
	for _, ch := range dhcpChanges {
		arg := fmt.Sprintf("dhcp.%s.%s=%s", ch.Section, ch.Option, ch.Value)
		if _, errOut, err := runCommand(4*time.Second, "uci", "set", arg); err != nil {
			return nil, httpErr(500, "uci_set_failed", fmt.Sprintf("uci set %s 失败: %v %s", ch.Option, err, truncate(errOut, 120)))
		}
	}
	if createDnsmasq {
		if _, errOut, err := runCommand(4*time.Second, "uci", "set", fmt.Sprintf("dhcp.%s=dnsmasq", dnsName)); err != nil {
			return nil, httpErr(500, "uci_set_failed", fmt.Sprintf("创建 dnsmasq 配置失败: %v %s", err, truncate(errOut, 120)))
		}
	}
	if dnsChanged {
		_, _, _ = runCommand(4*time.Second, "uci", "-q", "delete", fmt.Sprintf("dhcp.%s.server", dnsName))
		for _, server := range finalDNS {
			if _, errOut, err := runCommand(4*time.Second, "uci", "add_list", fmt.Sprintf("dhcp.%s.server=%s", dnsName, server)); err != nil {
				return nil, httpErr(500, "uci_set_failed", fmt.Sprintf("写入 DNS 服务器失败: %v %s", err, truncate(errOut, 120)))
			}
		}
	}
	if createDHCP || len(dhcpChanges) > 0 || dnsChanged {
		if _, errOut, err := runCommand(4*time.Second, "uci", "commit", "dhcp"); err != nil {
			return nil, httpErr(500, "uci_commit_failed", fmt.Sprintf("uci commit dhcp 失败: %v %s", err, truncate(errOut, 120)))
		}
	}

	lanIPChanged := finalIP != oldIP || finalMask != oldMask
	if lanIPChanged {
		// 先返回响应，再延迟重载网络，避免管理连接在响应前被切断。
		go func() {
			time.Sleep(1500 * time.Millisecond)
			_, _, _ = runCommand(25*time.Second, "/bin/sh", "-c", "/etc/init.d/network reload; sleep 1; /etc/init.d/dnsmasq reload")
		}()
		mergeMap(lanResult, map[string]any{
			"accepted":         true,
			"changed":          true,
			"reloaded":         false,
			"reload_scheduled": true,
			"changes":          planned,
			"message":          fmt.Sprintf("LAN 配置已保存，路由器将在 1.5 秒后重载网络，新管理地址为 http://%s", finalIP),
		})
		return lanResult, nil
	}
	if createDHCP || len(dhcpChanges) > 0 || dnsChanged {
		if err := reloadDnsmasq(); err != nil {
			return nil, httpErr(500, "dnsmasq_reload_failed", "配置已提交但重载 dnsmasq 失败: "+err.Error())
		}
	}
	mergeMap(lanResult, map[string]any{
		"accepted": true,
		"changed":  true,
		"reloaded": true,
		"changes":  planned,
	})
	return lanResult, nil
}

func maskPrefix(mask uint32) int {
	ones, _ := net.IPMask(uint32ToBytes(mask)).Size()
	return ones
}

func uint32ToBytes(v uint32) []byte {
	buf := make([]byte, 4)
	binary.BigEndian.PutUint32(buf, v)
	return buf
}
