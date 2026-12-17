package main

import (
	"fmt"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

var (
	merlinOnce   sync.Once
	merlinCached bool
)

// isMerlinPlatform 检测当前是否运行在 ASUSWRT-Merlin（含 R7000 Koolshare 移植版）。
// 仅当存在 nvram 工具、缺少 OpenWrt release 文件且内核版本或 productid 表明为 Merlin 时返回 true。
func isMerlinPlatform() bool {
	merlinOnce.Do(func() {
		if fileExists("/etc/openwrt_release") {
			return
		}
		if lookPath("nvram") == "" {
			return
		}
		ver := strings.ToLower(readFileString("/proc/version"))
		if strings.Contains(ver, "merlin") || strings.Contains(ver, "asuswrt") {
			merlinCached = true
			return
		}
		if out, _, err := runCommand(2*time.Second, "nvram", "get", "productid"); err == nil && strings.TrimSpace(out) != "" {
			merlinCached = true
		}
	})
	return merlinCached
}

func merlinNVRAM(key string) string {
	out, _, err := runCommand(1500*time.Millisecond, "nvram", "get", key)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(out)
}

type merlinDeviceInfo struct {
	Hostname  string
	Model     string
	Board     string
	SoC       string
	CPUModel  string
	CPUCores  int
	Firmware  string
	Distro    string
	Revision  string
	Kernel    string
	Arch      string
	UptimeSec int64
	LANIP     string
	LANMask   string
	LANCIDR   string
	MAC       string
}

func cpuInfoField(data, key string) string {
	want := strings.ToLower(strings.TrimSpace(key))
	for _, line := range strings.Split(data, "\n") {
		k, v, ok := strings.Cut(line, ":")
		if !ok {
			continue
		}
		if strings.ToLower(strings.TrimSpace(k)) == want {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

func merlinCPUModel(cpuinfo string) string {
	raw := firstNonEmpty(cpuInfoField(cpuinfo, "Processor"), cpuInfoField(cpuinfo, "model name"))
	low := strings.ToLower(cpuinfo)
	if strings.Contains(low, "0xc09") {
		if raw != "" {
			return raw + " (Cortex-A9)"
		}
		return "ARMv7 Cortex-A9 (v7l)"
	}
	if raw != "" {
		return raw
	}
	return "ARMv7 Processor"
}

func merlinCIDR(ip, mask string) string {
	ip4 := net.ParseIP(strings.TrimSpace(ip)).To4()
	mask4 := net.ParseIP(strings.TrimSpace(mask)).To4()
	if ip4 == nil || mask4 == nil {
		return ""
	}
	ones, bits := net.IPMask(mask4).Size()
	if bits != 32 || ones <= 0 || ones > 32 {
		return ""
	}
	return fmt.Sprintf("%s/%d", ip4.String(), ones)
}

// merlinLANInfo 返回 LAN IP、子网掩码、MAC。
func merlinLANInfo() (string, string, string) {
	if ifc, err := net.InterfaceByName("br0"); err == nil {
		ip, _ := interfaceIPv4(ifc)
		mac := strings.ToUpper(ifc.HardwareAddr.String())
		mask := merlinNVRAM("lan_netmask")
		if mask == "" {
			mask = "255.255.255.0"
		}
		if ip != nil {
			return ip.String(), mask, firstNonEmpty(mac, merlinNVRAM("lan_hwaddr"))
		}
	}
	ip, ipnet, mac := bridgeLANInfo()
	mask := merlinNVRAM("lan_netmask")
	if mask == "" && ipnet != nil {
		mask = net.IP(ipnet.Mask).String()
	}
	if mask == "" {
		mask = "255.255.255.0"
	}
	return firstNonEmpty(ip, merlinNVRAM("lan_ipaddr")), mask, firstNonEmpty(mac, merlinNVRAM("lan_hwaddr"))
}

func readMerlinDevice() merlinDeviceInfo {
	cpuinfo := readFileString("/proc/cpuinfo")
	model := firstNonEmpty(merlinNVRAM("productid"), "ASUSWRT-Merlin")
	build := strings.TrimSpace(merlinNVRAM("buildno"))
	ext := strings.TrimSpace(merlinNVRAM("extendno"))
	revision := build
	if revision != "" && ext != "" {
		revision += "-" + ext
	} else if revision == "" {
		revision = ext
	}
	firmware := "ASUSWRT-Merlin " + model
	if revision != "" {
		firmware += " " + revision
	}
	hardware := cpuInfoField(cpuinfo, "Hardware")
	soc := hardware
	if strings.Contains(strings.ToLower(hardware), "northstar") {
		soc = "Broadcom Northstar (BCM4709/BCM5301x)"
	}
	arch, _, _ := runCommand(2*time.Second, "uname", "-m")
	arch = strings.TrimSpace(arch)
	if arch == "" {
		arch = runtime.GOARCH
	}
	uptimeSec := int64(0)
	if s := readFileString("/proc/uptime"); s != "" {
		fields := strings.Fields(s)
		if len(fields) > 0 {
			if f, err := strconv.ParseFloat(fields[0], 64); err == nil {
				uptimeSec = int64(f)
			}
		}
	}
	cores := countCPUCores(cpuinfo)
	if cores == 0 {
		cores = runtime.NumCPU()
	}
	lanIP, lanMask, mac := merlinLANInfo()
	return merlinDeviceInfo{
		Hostname:  firstNonEmpty(readFileString("/proc/sys/kernel/hostname"), "R7000"),
		Model:     model,
		Board:     firstNonEmpty(merlinNVRAM("model_name"), model),
		SoC:       firstNonEmpty(soc, model),
		CPUModel:  merlinCPUModel(cpuinfo),
		CPUCores:  cores,
		Firmware:  firmware,
		Distro:    "ASUSWRT-Merlin",
		Revision:  revision,
		Kernel:    readFileString("/proc/sys/kernel/osrelease"),
		Arch:      arch,
		UptimeSec: uptimeSec,
		LANIP:     lanIP,
		LANMask:   lanMask,
		LANCIDR:   merlinCIDR(lanIP, lanMask),
		MAC:       strings.ToUpper(mac),
	}
}

func collectMerlinBridgeNode(cfg *Config, baseURL string) BridgeNode {
	d := readMerlinDevice()
	_, ipnet, mac := bridgeLANInfo()
	cidr := d.LANCIDR
	if cidr == "" && ipnet != nil {
		cidr = ipnet.String()
	}
	if d.MAC == "" {
		d.MAC = strings.ToUpper(mac)
	}
	id := firstNonEmpty(strings.ReplaceAll(strings.ToUpper(d.MAC), ":", ""), d.Hostname, d.LANIP)
	name := firstNonEmpty(d.Hostname, d.Model, d.LANIP, "Merlin")
	return BridgeNode{
		ID:           id,
		Name:         name,
		Hostname:     d.Hostname,
		Model:        d.Model,
		SoC:          d.SoC,
		Arch:         d.Arch,
		Firmware:     d.Firmware,
		LANIP:        d.LANIP,
		LANMAC:       d.MAC,
		LANCIDR:      cidr,
		BaseURL:      baseURL,
		AgentVersion: Version,
	}
}

func collectMerlinWAN() WANInfo {
	ifname := firstNonEmpty(merlinNVRAM("wan0_ifname"), "vlan2")
	proto := firstNonEmpty(strings.ToLower(merlinNVRAM("wan0_proto")), "dhcp")
	ip := merlinNVRAM("wan0_ipaddr")
	gw := merlinNVRAM("wan0_gateway")
	state := strings.TrimSpace(merlinNVRAM("wan0_state_t"))
	dns := make([]string, 0)
	dnsRaw := strings.ReplaceAll(merlinNVRAM("wan0_dns"), ",", " ")
	for _, s := range strings.Fields(dnsRaw) {
		if strings.TrimSpace(s) != "" {
			dns = append(dns, strings.TrimSpace(s))
		}
	}
	status := "disconnected"
	internet := false
	if state == "2" || (ip != "" && ip != "0.0.0.0") {
		status = "connected"
		internet = true
	}
	mode := wanModeFromProto(proto)
	if mode == "" {
		mode = proto
	}
	return WANInfo{
		Interface: "wan",
		Status:    status,
		Internet:  internet,
		Proto:     mode,
		IP:        ip,
		Gateway:   gw,
		DNS:       dns,
		Device:    ifname,
		Note:      "ASUSWRT-Merlin nvram",
	}
}

func parseMerlinSSID(out string) string {
	s := strings.TrimSpace(out)
	if idx := strings.Index(s, "\""); idx >= 0 {
		if j := strings.LastIndex(s, "\""); j > idx {
			return s[idx+1 : j]
		}
	}
	if idx := strings.Index(s, ":"); idx >= 0 {
		s = strings.TrimSpace(s[idx+1:])
	}
	return s
}

var reMerlinChannel = regexp.MustCompile(`(?i)current\s+mac\s+channel\s+(\d+)`)

func parseMerlinChannel(out string) string {
	if m := reMerlinChannel.FindStringSubmatch(out); m != nil {
		return m[1]
	}
	fields := strings.Fields(out)
	for i := len(fields) - 1; i >= 0; i-- {
		if _, err := strconv.Atoi(fields[i]); err == nil {
			return fields[i]
		}
	}
	return ""
}

func parseMerlinWidth(chanspec, band string) string {
	s := strings.TrimSpace(chanspec)
	if idx := strings.Index(s, "("); idx >= 0 {
		s = strings.TrimSpace(s[:idx])
	}
	if idx := strings.Index(s, "/"); idx >= 0 {
		w := strings.TrimSpace(s[idx+1:])
		if n, err := strconv.Atoi(w); err == nil && n > 0 {
			return fmt.Sprintf("%d MHz", n)
		}
	}
	if band == "2.4G" {
		return "20 MHz"
	}
	return "20 MHz"
}

func merlinWifiSecurity(prefix string) string {
	auth := strings.ToLower(strings.TrimSpace(merlinNVRAM(prefix + "_auth_mode_x")))
	crypto := strings.ToLower(strings.TrimSpace(merlinNVRAM(prefix + "_crypto")))
	if auth == "" || auth == "open" || auth == "none" {
		return "开放"
	}
	base := strings.ToUpper(auth)
	switch {
	case strings.Contains(auth, "wpa3") && strings.Contains(auth, "wpa2"), strings.Contains(auth, "sae") && strings.Contains(auth, "psk2"):
		base = "WPA2/WPA3"
	case strings.Contains(auth, "wpa3") || strings.Contains(auth, "sae"):
		base = "WPA3"
	case strings.Contains(auth, "psk2") || strings.Contains(auth, "wpa2"):
		base = "WPA2-PSK"
	case strings.Contains(auth, "psk"):
		base = "WPA-PSK"
	case strings.Contains(auth, "wpa"):
		base = "WPA"
	}
	if crypto != "" && crypto != "none" && crypto != "open" {
		if crypto == "aes" {
			return base + " (AES)"
		}
		if crypto == "tkip+aes" || crypto == "aes+tkip" {
			return base + " (TKIP+AES)"
		}
		return base + " (" + strings.ToUpper(crypto) + ")"
	}
	return base
}

var (
	reMerlinMAC      = regexp.MustCompile(`(?i)([0-9a-f]{2}(?::[0-9a-f]{2}){5}|[0-9a-f]{12})`)
	reMerlinRSSI     = regexp.MustCompile(`(?i)rssi[:=\s]+(-?\d+)`)
	reMerlinRate     = regexp.MustCompile(`(?i)(?:tx\s+)?rate[:=\s]+([\d.]+)`)
	reMerlinRoboPort = regexp.MustCompile(`(?m)^Port\s+(\d+):\s+(\S+)\s+(\S+).*?vlan:\s*(\d+).*?mac:\s*([0-9A-Fa-f:]{17})`)
)

func parseMerlinStations(ifname, band, ssid string) []stationInfo {
	assocOut, _, err := runCommand(25*time.Second, "wl", "-i", ifname, "assoclist")
	if err != nil || strings.TrimSpace(assocOut) == "" {
		return []stationInfo{}
	}
	stations := make([]stationInfo, 0)
	seen := map[string]bool{}
	for _, line := range strings.Split(assocOut, "\n") {
		m := reMerlinMAC.FindStringSubmatch(line)
		if m == nil {
			continue
		}
		mac := normalizeMAC(m[1])
		if mac == "" || seen[mac] {
			continue
		}
		seen[mac] = true
		st := stationInfo{MAC: mac, Ifname: ifname, Band: band, SSID: ssid}
		infoOut, _, _ := runCommand(2*time.Second, "wl", "-i", ifname, "sta_info", mac)
		if rm := reMerlinRSSI.FindStringSubmatch(infoOut); rm != nil {
			if v, err := strconv.Atoi(rm[1]); err == nil {
				st.RSSIDbm = &v
			}
		}
		if rr := reMerlinRate.FindStringSubmatch(infoOut); rr != nil {
			if v, err := strconv.ParseFloat(rr[1], 64); err == nil {
				st.TxRateMbps = v
				st.RxRateMbps = v
			}
		}
		stations = append(stations, st)
	}
	return stations
}

func collectMerlinWifi() ([]WifiInfo, []stationInfo) {
	wifiList := make([]WifiInfo, 0)
	stations := make([]stationInfo, 0)
	type radioDef struct{ prefix, ifname, defaultBand string }
	defs := []radioDef{
		{"wl0", firstNonEmpty(merlinNVRAM("wl0_ifname"), "eth1"), "2.4G"},
		{"wl1", firstNonEmpty(merlinNVRAM("wl1_ifname"), "eth2"), "5G"},
	}
	for _, d := range defs {
		if !fileExists("/sys/class/net/" + d.ifname) {
			continue
		}
		band := d.defaultBand
		if b, _, err := runCommand(2*time.Second, "wl", "-i", d.ifname, "band"); err == nil {
			switch strings.ToLower(strings.TrimSpace(b)) {
			case "b", "g":
				band = "2.4G"
			case "a":
				band = "5G"
			}
		}
		ssidOut, _, ssidErr := runCommand(2*time.Second, "wl", "-i", d.ifname, "ssid")
		ssid := parseMerlinSSID(ssidOut)
		if ssid == "" {
			ssid = merlinNVRAM(d.prefix + "_ssid")
		}
		chOut, _, _ := runCommand(2*time.Second, "wl", "-i", d.ifname, "channel")
		channel := parseMerlinChannel(chOut)
		if channel == "" {
			channel = merlinNVRAM(d.prefix + "_channel")
		}
		csOut, _, _ := runCommand(2*time.Second, "wl", "-i", d.ifname, "chanspec")
		width := parseMerlinWidth(csOut, band)
		stList := parseMerlinStations(d.ifname, band, ssid)
		stations = append(stations, stList...)
		enabled := ssidErr == nil && ssid != ""
		if strings.TrimSpace(merlinNVRAM(d.prefix+"_bss_enabled")) == "0" || strings.TrimSpace(merlinNVRAM(d.prefix+"_radio")) == "0" {
			enabled = false
		}
		wifiList = append(wifiList, WifiInfo{
			Band:     band,
			Device:   d.ifname,
			Ifname:   d.ifname,
			SSID:     ssid,
			Enabled:  enabled,
			Channel:  channel,
			Width:    width,
			Security: merlinWifiSecurity(d.prefix),
			Clients:  len(stList),
		})
	}
	return wifiList, stations
}

func parseMerlinStaticDHCP(raw string) map[string]string {
	out := map[string]string{}
	re := regexp.MustCompile(`(?i)<([0-9a-f:]{17}|[0-9a-f]{12})>(\d{1,3}(?:\.\d{1,3}){3})`)
	for _, m := range re.FindAllStringSubmatch(raw, -1) {
		if mac := normalizeMAC(m[1]); mac != "" {
			out[mac] = m[2]
		}
	}
	return out
}

func collectMerlinClients(lanIP, lanMAC string) ([]ClientInfo, map[string]*ClientInfo) {
	leaseRaw := readFileString("/var/lib/misc/dnsmasq.leases")
	if strings.TrimSpace(leaseRaw) == "" {
		leaseRaw = readFileString("/tmp/dhcp.leases")
	}
	leases := parseDHCPLeases(leaseRaw)
	arpEntries := parseARP(readFileString("/proc/net/arp"))
	staticMap := parseMerlinStaticDHCP(merlinNVRAM("dhcp_staticlist"))
	_, stations := collectMerlinWifi()

	clientMap := map[string]*ClientInfo{}
	ensure := func(mac string) *ClientInfo {
		mac = normalizeMAC(mac)
		if mac == "" {
			return nil
		}
		if mac == strings.ToUpper(lanMAC) || strings.HasPrefix(mac, "FF:FF:FF:FF:FF:FF") || mac == "00:00:00:00:00:00" {
			return nil
		}
		if c, ok := clientMap[mac]; ok {
			return c
		}
		c := &ClientInfo{MAC: mac, Online: true}
		if ip, ok := staticMap[mac]; ok {
			c.IP = ip
			c.Bound = true
		}
		clientMap[mac] = c
		return c
	}

	for _, l := range leases {
		c := ensure(l.MAC)
		if c == nil {
			continue
		}
		if c.IP == "" {
			c.IP = l.IP
		}
		if c.Name == "" {
			c.Name = l.Hostname
		}
		if c.Connection == "" {
			c.Connection = "有线"
			c.Wired = true
			c.Ifname = "br0"
		}
	}
	// 静态绑定但当前未在租约表里的终端也显示（由 ARP 在线状态决定）。
	for mac, ip := range staticMap {
		if c := ensure(mac); c != nil && c.IP == "" {
			c.IP = ip
		}
	}
	for _, a := range arpEntries {
		if !a.Complete || a.IP == "" || a.IP == lanIP {
			continue
		}
		dev := strings.ToLower(strings.TrimSpace(a.Device))
		if strings.HasPrefix(dev, "vlan2") || strings.HasPrefix(dev, "eth1") || strings.HasPrefix(dev, "eth2") || dev == "lo" {
			continue
		}
		c := ensure(a.MAC)
		if c == nil {
			continue
		}
		if c.IP == "" {
			c.IP = a.IP
		}
		if c.Connection == "" {
			c.Connection = "有线"
			c.Wired = true
			c.Ifname = firstNonEmpty(a.Device, "br0")
		}
	}
	for _, st := range stations {
		c := ensure(st.MAC)
		if c == nil {
			continue
		}
		c.Wired = false
		c.Ifname = st.Ifname
		c.Connection = st.Band + " Wi-Fi"
		c.RSSIDbm = st.RSSIDbm
		c.TxRateMbps = st.TxRateMbps
		c.RxRateMbps = st.RxRateMbps
		c.Online = true
	}
	updateClientTraffic(clientMap, lanIP)

	out := make([]ClientInfo, 0, len(clientMap))
	for _, c := range clientMap {
		if c.Online && c.IP == "" && c.Name == "" && c.Connection == "" {
			continue
		}
		out = append(out, *c)
	}
	sort.Slice(out, func(i, j int) bool {
		ipI := net.ParseIP(out[i].IP).To4()
		ipJ := net.ParseIP(out[j].IP).To4()
		if ipI != nil && ipJ != nil {
			ai := uint32(ipI[0])<<24 | uint32(ipI[1])<<16 | uint32(ipI[2])<<8 | uint32(ipI[3])
			aj := uint32(ipJ[0])<<24 | uint32(ipJ[1])<<16 | uint32(ipJ[2])<<8 | uint32(ipJ[3])
			if ai != aj {
				return ai < aj
			}
		} else if out[i].IP != out[j].IP {
			return out[i].IP < out[j].IP
		}
		return out[i].MAC < out[j].MAC
	})
	return out, clientMap
}

type merlinSwitchPort struct {
	Port    int
	Speed   int
	Duplex  string
	Enabled bool
	VLAN    string
	MAC     string
}

func parseMerlinRobocfg(out string) map[int]merlinSwitchPort {
	res := map[int]merlinSwitchPort{}
	for _, m := range reMerlinRoboPort.FindAllStringSubmatch(out, -1) {
		port, _ := strconv.Atoi(m[1])
		statusToken := strings.ToUpper(m[2])
		enabled := strings.ToLower(m[3]) != "disabled" && statusToken != "DOWN"
		speed := 0
		duplex := ""
		if statusToken != "DOWN" {
			if strings.HasSuffix(statusToken, "FD") {
				duplex = "full"
				statusToken = strings.TrimSuffix(statusToken, "FD")
			} else if strings.HasSuffix(statusToken, "HD") {
				duplex = "half"
				statusToken = strings.TrimSuffix(statusToken, "HD")
			}
			if n, err := strconv.Atoi(statusToken); err == nil && n > 0 {
				speed = n
			} else if n, err := strconv.Atoi(m[2]); err == nil && n > 0 {
				speed = n
			}
		}
		res[port] = merlinSwitchPort{
			Port:    port,
			Speed:   speed,
			Duplex:  duplex,
			Enabled: enabled,
			VLAN:    m[4],
			MAC:     strings.ToUpper(m[5]),
		}
	}
	return res
}

func merlinCounterRate(prev, cur netCounters, dt float64) (uint64, uint64) {
	if dt <= 0 {
		return 0, 0
	}
	return calcRateBps(prev.RxBytes, cur.RxBytes, dt), calcRateBps(prev.TxBytes, cur.TxBytes, dt)
}

func collectMerlinPorts(prevDev, curDev map[string]netCounters, dt float64, wifiList []WifiInfo, wan WANInfo, usbWAN USBWANConfigInfo, lanIP, lanMAC string) []PortInfo {
	ports := make([]PortInfo, 0)
	roboOut, _, _ := runCommand(2*time.Second, "robocfg", "show")
	swPorts := parseMerlinRobocfg(roboOut)

	// 物理口：R7000 的 vlan2ports=0 5，vlan1ports=1 2 3 4 5*。
	portName := func(n int) (string, string, string) {
		switch n {
		case 0:
			return "wan", "WAN", "wan"
		case 1:
			return "port1", "LAN1", "lan"
		case 2:
			return "port2", "LAN2", "lan"
		case 3:
			return "port3", "LAN3", "lan"
		case 4:
			return "port4", "LAN4", "lan"
		}
		return "", "", "other"
	}
	for n := 0; n <= 4; n++ {
		sp, ok := swPorts[n]
		if !ok {
			continue
		}
		name, label, kind := portName(n)
		if name == "" {
			continue
		}
		var speedPtr *int
		link := "down"
		carrier := false
		if sp.Enabled && sp.Speed > 0 {
			link = "up"
			carrier = true
			v := sp.Speed
			speedPtr = &v
		}
		p := PortInfo{
			Name:      name,
			Label:     label,
			Kind:      kind,
			Link:      link,
			Carrier:   carrier,
			SpeedMbps: speedPtr,
			Duplex:    sp.Duplex,
			MAC:       sp.MAC,
		}
		if p.MAC == "00:00:00:00:00:00" {
			p.MAC = ""
		}
		if n == 0 {
			if strings.EqualFold(wan.Status, "connected") {
				p.Link = "up"
				p.Carrier = true
			}
			p.IPv4 = wan.IP
			if p.MAC == "00:00:00:00:00:00" {
				p.MAC = ""
			}
			if wan.Device != "" {
				p.Name = wan.Device
				if mac := strings.ToUpper(readFileString("/sys/class/net/" + wan.Device + "/address")); mac != "" && p.MAC == "" {
					p.MAC = mac
				}
				cur := curDev[wan.Device]
				prev := prevDev[wan.Device]
				p.RxBytes, p.TxBytes = cur.RxBytes, cur.TxBytes
				p.RxPackets, p.TxPackets = cur.RxPackets, cur.TxPackets
				p.RxErrs, p.TxErrs = cur.RxErrs, cur.TxErrs
				p.RxRateBps, p.TxRateBps = merlinCounterRate(prev, cur, dt)
			}
		}
		ports = append(ports, p)
	}

	// br0 网桥聚合口。
	if fileExists("/sys/class/net/br0") {
		cur := curDev["br0"]
		prev := prevDev["br0"]
		link := "down"
		carrier := strings.TrimSpace(readFileString("/sys/class/net/br0/carrier")) == "1" || strings.TrimSpace(readFileString("/sys/class/net/br0/operstate")) == "up"
		if carrier {
			link = "up"
		}
		rxRate, txRate := merlinCounterRate(prev, cur, dt)
		ports = append(ports, PortInfo{
			Name:      "br0",
			Label:     "LAN 网桥 (br0)",
			Kind:      "bridge",
			Link:      link,
			Carrier:   carrier,
			MAC:       lanMAC,
			IPv4:      lanIP,
			RxBytes:   cur.RxBytes,
			TxBytes:   cur.TxBytes,
			RxPackets: cur.RxPackets,
			TxPackets: cur.TxPackets,
			RxErrs:    cur.RxErrs,
			TxErrs:    cur.TxErrs,
			RxRateBps: rxRate,
			TxRateBps: txRate,
		})
	}

	// 无线射频口。
	for _, w := range wifiList {
		if w.Ifname == "" || !fileExists("/sys/class/net/"+w.Ifname) {
			continue
		}
		cur := curDev[w.Ifname]
		prev := prevDev[w.Ifname]
		link := "down"
		carrier := w.Enabled
		if carrier {
			link = "up"
		}
		rxRate, txRate := merlinCounterRate(prev, cur, dt)
		ports = append(ports, PortInfo{
			Name:      w.Ifname,
			Label:     w.Band + " Wi-Fi (" + w.Ifname + ")",
			Kind:      "wifi",
			Link:      link,
			Carrier:   carrier,
			MAC:       strings.ToUpper(readFileString("/sys/class/net/" + w.Ifname + "/address")),
			SSID:      w.SSID,
			RxBytes:   cur.RxBytes,
			TxBytes:   cur.TxBytes,
			RxPackets: cur.RxPackets,
			TxPackets: cur.TxPackets,
			RxErrs:    cur.RxErrs,
			TxErrs:    cur.TxErrs,
			RxRateBps: rxRate,
			TxRateBps: txRate,
		})
	}

	// USB_WAN 接口（USB 网卡 / RNDIS / 4G USB Modem）。
	if usbWAN.Present && usbWAN.Ifname != "" {
		if _, err := net.InterfaceByName(usbWAN.Ifname); err == nil {
			cur := curDev[usbWAN.Ifname]
			prev := prevDev[usbWAN.Ifname]
			base := filepath.Join("/sys/class/net", usbWAN.Ifname)
			carrier := strings.TrimSpace(readFileString(filepath.Join(base, "carrier"))) == "1"
			oper := strings.ToLower(strings.TrimSpace(readFileString(filepath.Join(base, "operstate"))))
			link := "down"
			if carrier || oper == "up" {
				link = "up"
				carrier = true
			}
			ipv4 := ""
			if ifc, err := net.InterfaceByName(usbWAN.Ifname); err == nil {
				if addrs, err := ifc.Addrs(); err == nil {
					for _, a := range addrs {
						if ipn, ok := a.(*net.IPNet); ok {
							if v4 := ipn.IP.To4(); v4 != nil {
								ipv4 = v4.String()
								break
							}
						}
					}
				}
			}
			rxRate, txRate := merlinCounterRate(prev, cur, dt)
			ports = append(ports, PortInfo{
				Name:      usbWAN.Ifname,
				Label:     "USB_WAN",
				Kind:      "usb_wan",
				Link:      link,
				Carrier:   carrier,
				SpeedMbps: readUSBWANSpeed(usbWAN.Ifname),
				MAC:       strings.ToUpper(strings.TrimSpace(readFileString(filepath.Join(base, "address")))),
				IPv4:      ipv4,
				RxBytes:   cur.RxBytes,
				TxBytes:   cur.TxBytes,
				RxPackets: cur.RxPackets,
				TxPackets: cur.TxPackets,
				RxErrs:    cur.RxErrs,
				TxErrs:    cur.TxErrs,
				RxRateBps: rxRate,
				TxRateBps: txRate,
			})
		}
	}
	return ports
}

func merlinNetDevIsUSB(name string) bool {
	drv := strings.ToLower(strings.TrimSpace(readUSBWANDriver(name)))
	for _, key := range []string{"rndis", "cdc_", "qmi", "usbnet", "usb"} {
		if drv != "" && strings.Contains(drv, key) {
			return true
		}
	}
	target, err := filepath.EvalSymlinks(filepath.Join("/sys/class/net", name, "device"))
	if err == nil && strings.Contains(strings.ToLower(target), "/usb") {
		return true
	}
	return false
}

// merlinUSBWANInfo 读取 ASUSWRT-Merlin 的双 WAN / USB Modem 配置和当前 USB 网卡状态。
// 梅林界面中的“Second WAN / 3G/4G USB Modem”对应 nvram 的 wans_dualwan、wan1_* 与 modem_*。
func merlinUSBWANInfo() USBWANConfigInfo {
	info := USBWANConfigInfo{
		Supported:    true,
		Configurable: false,
		Section:      "USB_WAN",
		Ifname:       "usb0",
		Proto:        "dhcp",
		Mode:         "dhcp",
		Link:         "absent",
		Driver:       "cdc_ether / rndis_host / qmi_wwan",
	}
	dual := strings.Fields(strings.ToLower(merlinNVRAM("wans_dualwan")))
	usbDual := false
	for _, item := range dual {
		if strings.Contains(item, "usb") {
			usbDual = true
			break
		}
	}
	usbEnable := merlinNVRAM("usb_enable") != "0"
	modemEnable := merlinNVRAM("modem_enable") == "1"
	wan1Enable := merlinNVRAM("wan1_enable") == "1"
	if (usbDual || modemEnable) && usbEnable {
		info.Configured = true
		info.Auto = strings.EqualFold(strings.TrimSpace(merlinNVRAM("wans_mode")), "fo") || wan1Enable
	} else if wan1Enable && usbEnable {
		info.Configured = true
		info.Auto = true
	}
	proto := strings.ToLower(strings.TrimSpace(merlinNVRAM("wan1_proto")))
	if proto != "" {
		info.Proto = proto
		info.Mode = firstNonEmpty(wanModeFromProto(proto), proto)
	}
	if ifn := strings.TrimSpace(merlinNVRAM("wan1_ifname")); ifn != "" {
		info.Ifname = ifn
	}
	entries, err := os.ReadDir("/sys/class/net")
	if err == nil {
		candidates := make([]string, 0, len(entries))
		for _, e := range entries {
			name := e.Name()
			low := strings.ToLower(name)
			if name == "lo" || strings.HasPrefix(low, "br") || name == "eth0" || name == "eth1" {
				continue
			}
			if isUSBNetName(name) || strings.HasPrefix(low, "wwan") || merlinNetDevIsUSB(name) {
				candidates = append(candidates, name)
			}
		}
		chosen := ""
		for _, name := range candidates {
			if name == info.Ifname {
				chosen = name
				break
			}
		}
		if chosen == "" && len(candidates) > 0 {
			chosen = candidates[0]
		}
		if chosen != "" {
			info.Ifname = chosen
			info.Present = true
			base := filepath.Join("/sys/class/net", chosen)
			carrier := strings.TrimSpace(readFileString(filepath.Join(base, "carrier"))) == "1"
			oper := strings.ToLower(strings.TrimSpace(readFileString(filepath.Join(base, "operstate"))))
			if carrier || oper == "up" {
				info.Link = "up"
			} else {
				info.Link = "down"
			}
			if drv := strings.TrimSpace(readUSBWANDriver(chosen)); drv != "" {
				info.Driver = drv
			}
		}
	}
	return info
}

func merlinNetFeatures() NetFeatureInfo {
	tcpCC := strings.TrimSpace(readFileString("/proc/sys/net/ipv4/tcp_congestion_control"))
	tcpAvail := strings.Fields(readFileString("/proc/sys/net/ipv4/tcp_available_congestion_control"))
	if len(tcpAvail) == 0 && tcpCC != "" {
		tcpAvail = []string{tcpCC}
	}
	return NetFeatureInfo{
		TCPCongestionControl: tcpCC,
		TCPAvailable:         tcpAvail,
	}
}

func collectMerlinSnapshot(cfg *Config) *Snapshot {
	snap := &Snapshot{
		OK:          true,
		CollectedAt: time.Now().Format(time.RFC3339),
		Agent: AgentInfo{
			Version:           Version,
			Listen:            cfg.Listen,
			AllowWrite:        cfg.AllowWrite,
			UptimeSec:         int64(time.Since(processStart).Seconds()),
			FirewallAuto:      cfg.FirewallAuto,
			FirewallWhitelist: append([]string{}, cfg.FirewallWhitelist...),
		},
		Ports:   make([]PortInfo, 0),
		Wifi:    make([]WifiInfo, 0),
		Clients: make([]ClientInfo, 0),
	}
	snap.WAN.DNS = make([]string, 0)
	snap.HNAT.PPE = make([]PPEInfo, 0)
	snap.System.Load = []float64{}
	snap.System.CPUPerCorePct = []float64{}

	stat1 := readFileString("/proc/stat")
	dev1Raw := readFileString("/proc/net/dev")
	t1 := time.Now()
	prevAgg, prevCores := parseCPUTimes(stat1)
	prevDev := parseProcNetDev(dev1Raw)

	time.Sleep(250 * time.Millisecond)

	stat2 := readFileString("/proc/stat")
	dev2Raw := readFileString("/proc/net/dev")
	t2 := time.Now()
	dt := t2.Sub(t1).Seconds()
	curAgg, curCores := parseCPUTimes(stat2)
	curDev := parseProcNetDev(dev2Raw)
	cpuPct, perCore := calcCPUUsage(prevAgg, prevCores, curAgg, curCores)

	dev := readMerlinDevice()
	snap.Device = DeviceInfo{
		Hostname:  dev.Hostname,
		Model:     dev.Model,
		Board:     dev.Board,
		SoC:       dev.SoC,
		CPUModel:  dev.CPUModel,
		CPUCores:  dev.CPUCores,
		Firmware:  dev.Firmware,
		Distro:    dev.Distro,
		Revision:  dev.Revision,
		Kernel:    dev.Kernel,
		Arch:      dev.Arch,
		UptimeSec: dev.UptimeSec,
		LANIP:     dev.LANIP,
		MAC:       dev.MAC,
	}

	snap.WAN = collectMerlinWAN()
	snap.USBWAN = merlinUSBWANInfo()
	snap.Features = merlinNetFeatures()
	snap.Features.USBWANSupported = snap.USBWAN.Supported

	mem := buildMemoryInfo(parseMeminfo(readFileString("/proc/meminfo")))
	load := parseLoadavg(readFileString("/proc/loadavg"))
	ctCount := 0
	if v, ok := readIntFile("/proc/sys/net/netfilter/nf_conntrack_count"); ok {
		ctCount = v
	} else if raw := readFileString("/proc/net/nf_conntrack"); raw != "" {
		for _, line := range strings.Split(raw, "\n") {
			if strings.TrimSpace(line) != "" {
				ctCount++
			}
		}
	}
	ctMax := 0
	if v, ok := readIntFile("/proc/sys/net/netfilter/nf_conntrack_max"); ok {
		ctMax = v
	}
	ctPct := 0.0
	if ctMax > 0 {
		ctPct = round1(float64(ctCount) / float64(ctMax) * 100)
	}
	storage := diskUsage("/jffs")
	if storage.Total == 0 {
		storage = diskUsage("/")
	}
	snap.System = SystemInfo{
		Load:          load,
		CPUUsagePct:   cpuPct,
		CPUPerCorePct: perCore,
		Memory:        mem,
		Storage:       storage,
		Conntrack:     ConntrackInfo{Count: ctCount, Max: ctMax, UsagePct: ctPct},
		SockStat:      parseSockStat(readFileString("/proc/net/sockstat")),
	}
	snap.HNAT = HNATInfo{
		Supported: false,
		PPE:       make([]PPEInfo, 0),
		Note:      "ASUSWRT-Merlin 平台不提供 OpenWrt HNAT / PPE 统计",
	}

	wifiList, _ := collectMerlinWifi()
	snap.Wifi = wifiList
	clients, clientMap := collectMerlinClients(dev.LANIP, dev.MAC)
	snap.Clients = clients
	snap.Ports = collectMerlinPorts(prevDev, curDev, dt, wifiList, snap.WAN, snap.USBWAN, dev.LANIP, dev.MAC)

	clientCount := len(clientMap)
	snap.Mesh = MeshInfo{
		Supported: false,
		Standard:  "ASUSWRT-Merlin 单机",
		Controller: ControllerInfo{
			ID:        "ctrl-" + firstNonEmpty(dev.MAC, dev.Hostname),
			Name:      firstNonEmpty(dev.Hostname, dev.Model, "Merlin"),
			Model:     dev.Model,
			IP:        dev.LANIP,
			Status:    "online",
			Backhaul:  "本地",
			Clients:   clientCount,
			UptimeSec: dev.UptimeSec,
		},
		Agents: []map[string]any{},
	}
	return snap
}

func readMerlinNetworkConfig() *NetworkConfigInfo {
	info := &NetworkConfigInfo{}
	proto := firstNonEmpty(strings.ToLower(merlinNVRAM("wan0_proto")), "dhcp")
	wan := WANConfigInfo{
		Section:     "wan",
		Ifname:      firstNonEmpty(merlinNVRAM("wan0_ifname"), "vlan2"),
		Proto:       proto,
		Mode:        firstNonEmpty(wanModeFromProto(proto), proto),
		Auto:        true,
		Username:    merlinNVRAM("wan0_username"),
		HasPassword: merlinNVRAM("wan0_passwd") != "" || merlinNVRAM("wan0_pppoe_passwd") != "",
		IPAddr:      merlinNVRAM("wan0_ipaddr"),
		Netmask:     merlinNVRAM("wan0_netmask"),
		Gateway:     merlinNVRAM("wan0_gateway"),
		DNS:         make([]string, 0),
	}
	dnsRaw := strings.ReplaceAll(merlinNVRAM("wan0_dns"), ",", " ")
	for _, s := range strings.Fields(dnsRaw) {
		wan.DNS = append(wan.DNS, s)
	}
	info.WAN = wan
	info.DNS = DNSConfigInfo{Section: "wan", Servers: append([]string{}, wan.DNS...)}

	lanIP, lanMask, _ := merlinLANInfo()
	lan := LANConfigInfo{
		Section:       "lan",
		Ifname:        "br0",
		IPAddr:        lanIP,
		Netmask:       lanMask,
		DHCPAvailable: true,
		DHCPEnabled:   merlinNVRAM("dhcp_enable_x") != "0",
		LeaseTime:     merlinNVRAM("dhcp_lease"),
	}
	startIP := merlinNVRAM("dhcp_start")
	endIP := merlinNVRAM("dhcp_end")
	startOffset := 0
	limit := 0
	if parts := strings.Split(startIP, "."); len(parts) == 4 {
		startOffset, _ = strconv.Atoi(parts[3])
	}
	if parts := strings.Split(endIP, "."); len(parts) == 4 {
		endOffset, _ := strconv.Atoi(parts[3])
		if endOffset >= startOffset && startOffset > 0 {
			limit = endOffset - startOffset + 1
		}
	}
	if startOffset <= 0 {
		startOffset = 100
	}
	if limit <= 0 {
		limit = 150
	}
	lan.DHCPStart = startOffset
	lan.DHCPLimit = limit
	lan.DHCPStartIP = startIP
	lan.DHCPEndIP = endIP
	if lan.DHCPStartIP == "" || lan.DHCPEndIP == "" {
		if sub, ok := newIPv4Subnet(lan.IPAddr, lan.Netmask); ok {
			if lan.DHCPStartIP == "" {
				if ip, ok := ipFromOffset(sub, startOffset); ok {
					lan.DHCPStartIP = ip
				}
			}
			if lan.DHCPEndIP == "" {
				if ip, ok := ipFromOffset(sub, startOffset+limit-1); ok {
					lan.DHCPEndIP = ip
				}
			}
		}
	}
	info.LAN = lan
	usb := merlinUSBWANInfo()
	info.Features = merlinNetFeatures()
	info.Features.USBWANSupported = usb.Supported
	info.USBWAN = usb
	return info
}

// persistMerlinToken 将注册下发的 Token 写回 JFFS 配置文件，重启后仍然保留。
func persistMerlinToken(path, token string) error {
	if path == "" {
		path = "/jffs/opmanager/openwrt_manager.conf"
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return fmt.Errorf("读取配置 %s 失败: %w", path, err)
	}
	quote := "'" + token + "'"
	if strings.Contains(token, "'") {
		quote = `"` + token + `"`
	}
	lines := strings.Split(strings.ReplaceAll(string(data), "\r\n", "\n"), "\n")
	inMain := false
	foundMain := false
	replaced := false
	out := make([]string, 0, len(lines)+1)
	for _, line := range lines {
		trim := strings.TrimSpace(line)
		fields := splitUCIWords(trim)
		if len(fields) >= 1 && fields[0] == "config" {
			if inMain && !replaced {
				out = append(out, "\toption token "+quote)
				replaced = true
			}
			inMain = false
			if len(fields) >= 3 && strings.Trim(fields[2], `"'`) == "main" {
				inMain = true
				foundMain = true
			}
		}
		if inMain && len(fields) >= 3 && fields[0] == "option" && fields[1] == "token" {
			out = append(out, "\toption token "+quote)
			replaced = true
			continue
		}
		out = append(out, line)
	}
	if inMain && !replaced {
		out = append(out, "\toption token "+quote)
		replaced = true
	}
	if !foundMain {
		out = append([]string{"config manager 'main'", "\toption token " + quote}, out...)
	}
	content := strings.Join(out, "\n")
	if !strings.HasSuffix(content, "\n") {
		content += "\n"
	}
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		return fmt.Errorf("创建配置目录失败: %w", err)
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, []byte(content), 0600); err != nil {
		return fmt.Errorf("写入临时配置失败: %w", err)
	}
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
		return fmt.Errorf("替换配置失败: %w", err)
	}
	_ = os.Chmod(path, 0600)
	return nil
}

// applyMerlinFirewallRules 用 iptables 维护 8898 端口放行/白名单规则。
func applyMerlinFirewallRules(cfg *Config) error {
	if cfg == nil {
		return nil
	}
	if lookPath("iptables") == "" {
		return fmt.Errorf("未找到 iptables 命令")
	}
	port := listenPort(cfg)
	chain := "OPMANAGER-" + port
	if !cfg.FirewallAuto {
		_, _, _ = runCommand(2*time.Second, "iptables", "-D", "INPUT", "-j", chain)
		_, _, _ = runCommand(2*time.Second, "iptables", "-F", chain)
		_, _, _ = runCommand(2*time.Second, "iptables", "-X", chain)
		return nil
	}
	if _, _, err := runCommand(2*time.Second, "iptables", "-N", chain); err != nil {
		// 链已存在时会返回错误，继续清空重建。
		if _, _, ferr := runCommand(2*time.Second, "iptables", "-F", chain); ferr != nil {
			return fmt.Errorf("创建/清空 iptables 链 %s 失败: %v", chain, ferr)
		}
	} else if _, _, err := runCommand(2*time.Second, "iptables", "-F", chain); err != nil {
		return fmt.Errorf("清空 iptables 链 %s 失败: %v", chain, err)
	}
	if len(cfg.FirewallWhitelist) == 0 {
		rule := []string{"-A", chain, "-p", "tcp", "--dport", port, "-j", "ACCEPT"}
		if _, errOut, err := runCommand(3*time.Second, "iptables", rule...); err != nil {
			return fmt.Errorf("写入防火墙放行规则失败: %v %s", err, truncate(errOut, 160))
		}
	} else {
		for _, cidr := range cfg.FirewallWhitelist {
			rule := []string{"-A", chain, "-s", cidr, "-p", "tcp", "--dport", port, "-j", "ACCEPT"}
			if _, errOut, err := runCommand(3*time.Second, "iptables", rule...); err != nil {
				return fmt.Errorf("写入白名单规则 %s 失败: %v %s", cidr, err, truncate(errOut, 160))
			}
		}
		rule := []string{"-A", chain, "-p", "tcp", "--dport", port, "-j", "DROP"}
		if _, errOut, err := runCommand(3*time.Second, "iptables", rule...); err != nil {
			return fmt.Errorf("写入白名单兜底规则失败: %v %s", err, truncate(errOut, 160))
		}
	}
	if _, _, err := runCommand(2*time.Second, "iptables", "-C", "INPUT", "-j", chain); err != nil {
		if _, errOut, err := runCommand(2*time.Second, "iptables", "-I", "INPUT", "1", "-j", chain); err != nil {
			return fmt.Errorf("挂载 iptables 链到 INPUT 失败: %v %s", err, truncate(errOut, 160))
		}
	}
	return nil
}

func actionSetWifiMerlin(req ActionRequest) (map[string]any, error) {
	bandRaw := strings.ToLower(strings.TrimSpace(paramString(req.Params, "band")))
	bothRaw := bandRaw == "both" || bandRaw == "all" || bandRaw == "dual" || bandRaw == "双频合一"
	smartRaw, hasSmart := req.Params["smart_connect"]
	smartRequested := hasSmart && jsonBool(smartRaw)
	unified := bothRaw || smartRequested
	if !unified && bandRaw == "" {
		return nil, httpErr(400, "invalid_band", "band 必须是 2.4G 或 5G，或在双频合一模式下传 smart_connect=true")
	}
	if !unified && bandRaw != "2g" && bandRaw != "5g" {
		return nil, httpErr(400, "invalid_band", "band 必须是 2.4G 或 5G，或使用 smart_connect=true")
	}
	prefixes := []string{"wl0"}
	if unified {
		prefixes = []string{"wl0", "wl1"}
	} else if bandRaw == "5g" {
		prefixes = []string{"wl1"}
	}

	changes := [][2]string{}
	printable := []string{}
	setChange := func(key, val string, secret bool) {
		for _, existing := range changes {
			if existing[0] == key {
				return
			}
		}
		changes = append(changes, [2]string{key, val})
		if secret {
			printable = append(printable, key+"（已隐藏）")
		} else {
			printable = append(printable, key+"="+val)
		}
	}
	if hasSmart {
		val := "0"
		if smartRequested {
			val = "1"
		}
		setChange("smart_connect_x", val, false)
	}
	if _, ok := req.Params["channel"]; ok && unified {
		return nil, httpErr(400, "invalid_channel", "双频合一 / Smart Connect 模式不支持单独指定信道")
	}
	if raw, ok := req.Params["ssid"]; ok {
		ssid := strings.TrimSpace(paramString(req.Params, "ssid"))
		if ssid == "" || utf8.RuneCountInString(ssid) > 32 || len(ssid) > 32 {
			return nil, httpErr(400, "invalid_ssid", "SSID 不能为空且不能超过 32 字节")
		}
		for _, r := range ssid {
			if r < 0x20 || r == 0x7f {
				return nil, httpErr(400, "invalid_ssid", "SSID 不能包含控制字符")
			}
		}
		_ = raw
		for _, prefix := range prefixes {
			setChange(prefix+"_ssid", ssid, false)
		}
	}
	if _, ok := req.Params["encryption"]; ok {
		enc := strings.ToLower(strings.TrimSpace(paramString(req.Params, "encryption")))
		authMode := ""
		crypto := ""
		switch {
		case enc == "" || enc == "open" || enc == "none" || enc == "off":
			authMode = "open"
			crypto = "none"
		case enc == "psk-mixed":
			authMode = "psk psk2"
			crypto = "tkip+aes"
		case enc == "psk":
			authMode = "psk"
			crypto = "aes"
		case enc == "psk2" || enc == "wpa2":
			authMode = "psk2"
			crypto = "aes"
		case strings.Contains(enc, "wpa3") || strings.Contains(enc, "sae"):
			return nil, httpErr(400, "unsupported_encryption", "该 Merlin 380.70 固件不支持 WPA3/SAE，请选择 psk、psk2 或 psk-mixed")
		default:
			if strings.Contains(enc, "wpa2") || strings.Contains(enc, "psk2") {
				authMode = "psk2"
				crypto = "aes"
			} else {
				return nil, httpErr(400, "unsupported_encryption", "暂不支持的加密方式: "+enc)
			}
		}
		for _, prefix := range prefixes {
			setChange(prefix+"_auth_mode_x", authMode, false)
			setChange(prefix+"_crypto", crypto, false)
		}
	}
	if _, ok := req.Params["key"]; ok {
		key := paramString(req.Params, "key")
		if key != "" {
			if len(key) < 8 || len(key) > 63 {
				return nil, httpErr(400, "invalid_key", "Wi-Fi 密码长度需为 8-63 个字符")
			}
			for i := 0; i < len(key); i++ {
				if key[i] < 32 || key[i] > 126 {
					return nil, httpErr(400, "invalid_key", "Wi-Fi 密码只能包含可打印 ASCII 字符")
				}
			}
			for _, prefix := range prefixes {
				setChange(prefix+"_wpa_psk", key, true)
				if _, hasEnc := req.Params["encryption"]; !hasEnc {
					if strings.EqualFold(merlinNVRAM(prefix+"_auth_mode_x"), "open") {
						setChange(prefix+"_auth_mode_x", "psk2", false)
						setChange(prefix+"_crypto", "aes", false)
					}
				}
			}
		}
	}
	if _, ok := req.Params["channel"]; ok && !unified {
		prefix := prefixes[0]
		ch := strings.TrimSpace(paramString(req.Params, "channel"))
		if strings.EqualFold(ch, "auto") || ch == "0" {
			setChange(prefix+"_channel", "0", false)
		} else {
			n, err := strconv.Atoi(ch)
			if err != nil || n <= 0 {
				return nil, httpErr(400, "invalid_channel", "信道必须是数字或 auto")
			}
			if bandRaw == "2g" && (n < 1 || n > 11) {
				return nil, httpErr(400, "invalid_channel", "2.4G 信道范围为 1-11")
			}
			if bandRaw == "5g" && n < 36 {
				return nil, httpErr(400, "invalid_channel", "5G 信道需为合法 5G 信道")
			}
			setChange(prefix+"_channel", ch, false)
		}
	}
	if raw, ok := req.Params["enabled"]; ok {
		_ = raw
		enabled := jsonBool(req.Params["enabled"])
		val := "0"
		if enabled {
			val = "1"
		}
		for _, prefix := range prefixes {
			setChange(prefix+"_radio", val, false)
			setChange(prefix+"_bss_enabled", val, false)
		}
	}
	if len(changes) == 0 {
		return nil, httpErr(400, "no_changes", "没有需要修改的 Wi-Fi 参数")
	}
	if req.DryRun {
		return map[string]any{
			"dry_run":         true,
			"planned":         printable,
			"smart_connect":   smartRequested,
			"unified":         unified,
			"target_prefixes": prefixes,
		}, nil
	}
	for _, kv := range changes {
		if _, errOut, err := runCommand(3*time.Second, "nvram", "set", kv[0]+"="+kv[1]); err != nil {
			return nil, httpErr(500, "nvram_set_failed", fmt.Sprintf("写入 nvram %s 失败: %v %s", kv[0], err, truncate(errOut, 160)))
		}
	}
	if _, errOut, err := runCommand(5*time.Second, "nvram", "commit"); err != nil {
		return nil, httpErr(500, "nvram_commit_failed", fmt.Sprintf("提交 nvram 失败: %v %s", err, truncate(errOut, 160)))
	}
	reloadTook, reloadOut, reloadErr := doWifiReload()
	result := map[string]any{
		"accepted":        true,
		"changed":         printable,
		"reloaded":        reloadErr == nil,
		"took_ms":         reloadTook,
		"output":          truncate(reloadOut, 200),
		"smart_connect":   smartRequested,
		"unified":         unified,
		"target_prefixes": prefixes,
	}
	if reloadErr != nil {
		result["warning"] = fmt.Sprintf("配置已提交，但重启无线失败: %v", reloadErr)
	}
	return result, nil
}
