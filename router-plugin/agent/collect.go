package main

import (
	"encoding/json"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"time"
)

var processStart = time.Now()

func readFileString(path string) string {
	data, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	return strings.TrimRight(string(data), "\x00\n")
}

func readIntFile(path string) (int, bool) {
	s := strings.TrimSpace(readFileString(path))
	if s == "" {
		return 0, false
	}
	v, err := strconv.Atoi(s)
	if err != nil {
		return 0, false
	}
	return v, true
}

type boardResponse struct {
	Kernel    string `json:"kernel"`
	Hostname  string `json:"hostname"`
	System    string `json:"system"`
	Model     string `json:"model"`
	BoardName string `json:"board_name"`
	Release   struct {
		Distribution string `json:"distribution"`
		Version      string `json:"version"`
		Target       string `json:"target"`
		Revision     string `json:"revision"`
		Description  string `json:"description"`
	} `json:"release"`
}

func collectSnapshot(cfg *Config) *Snapshot {
	if isMerlinPlatform() {
		return collectMerlinSnapshot(cfg)
	}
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

	// ---------- CPU 与网卡双采样（250ms） ----------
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

	// ---------- 设备与系统版本 ----------
	release := parseOpenwrtRelease(readFileString("/etc/openwrt_release"))
	cpuinfo := readFileString("/proc/cpuinfo")

	var board boardResponse
	if out, _, err := runCommand(2*time.Second, "ubus", "call", "system", "board"); err == nil && out != "" {
		_ = json.Unmarshal([]byte(out), &board)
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

	hostname := firstNonEmpty(board.Hostname, readFileString("/proc/sys/kernel/hostname"))
	kernel := firstNonEmpty(readFileString("/proc/sys/kernel/osrelease"), board.Kernel)
	model := firstNonEmpty(board.Model, readFileString("/proc/device-tree/model"))
	compat := readFileString("/proc/device-tree/compatible")
	soc := formatSoCFromCompatible(compat)
	cores := countCPUCores(cpuinfo)
	if cores == 0 {
		cores = runtime.NumCPU()
	}

	distroID := firstNonEmpty(release["DISTRIB_ID"], board.Release.Distribution, "OpenWrt")
	distroVer := firstNonEmpty(release["DISTRIB_RELEASE"], board.Release.Version)
	revision := firstNonEmpty(release["DISTRIB_REVISION"], board.Release.Revision)
	desc := firstNonEmpty(release["DISTRIB_DESCRIPTION"], board.Release.Description, distroID)
	arch := release["DISTRIB_ARCH"]
	if arch == "" {
		arch = board.Release.Target
	}
	distro := strings.TrimSpace(distroID + " " + distroVer)
	desc = strings.TrimSpace(desc)
	if desc == "" {
		desc = distroID
	}
	if revision != "" && !strings.Contains(desc, revision) {
		desc = strings.TrimSpace(desc + " " + revision)
	}
	firmware := desc
	if distroVer != "" && !strings.Contains(firmware, distroVer) {
		if firmware != "" {
			firmware = firmware + " · " + distro
		} else {
			firmware = distro
		}
	} else if firmware == "" {
		firmware = distro
	}

	// ---------- 网络接口（ubus dump） ----------
	ifaces := map[string]any{}
	if out, _, err := runCommand(2*time.Second, "ubus", "call", "network.interface", "dump"); err == nil && out != "" {
		if parsed, err := parseInterfaceDump([]byte(out)); err == nil {
			ifaces = parsed
		}
	}

	// LAN IP / MAC
	lanIP := ""
	if lan, ok := ifaces["lan"].(map[string]any); ok {
		lanIP, _, _, _, _, _, _ = extractInterfaceInfo(lan)
	}
	mac := strings.ToUpper(readFileString("/sys/class/net/br-lan/address"))
	if mac == "" {
		if ifc, err := net.InterfaceByName("br-lan"); err == nil {
			mac = strings.ToUpper(ifc.HardwareAddr.String())
		}
	}

	snap.Device = DeviceInfo{
		Hostname:  hostname,
		Model:     model,
		Board:     firstNonEmpty(board.BoardName, compat),
		SoC:       soc,
		CPUModel:  parseCPUModel(cpuinfo),
		CPUCores:  cores,
		Firmware:  firmware,
		Distro:    distro,
		Revision:  revision,
		Kernel:    kernel,
		Arch:      arch,
		UptimeSec: uptimeSec,
		LANIP:     lanIP,
		MAC:       mac,
	}

	// ---------- WAN ----------
	snap.WAN = collectWAN(ifaces)

	// ---------- USB_WAN 与转发特性 ----------
	netCfg, _ := loadUCIShow("network")
	snap.USBWAN = readUSBWANConfig(netCfg)
	snap.Features = collectNetFeatures(netCfg)
	usbWANDevice := detectUSBWANPortDevice(netCfg, ifaces)
	if usbWANDevice == "" && snap.USBWAN.Present {
		usbWANDevice = snap.USBWAN.Ifname
	}

	// ---------- 内存 / 存储 / 连接数 ----------
	mem := buildMemoryInfo(parseMeminfo(readFileString("/proc/meminfo")))
	load := parseLoadavg(readFileString("/proc/loadavg"))

	ctCount := 0
	ctMax := 0
	if v, ok := readIntFile("/proc/sys/net/netfilter/nf_conntrack_count"); ok {
		ctCount = v
	} else if raw := readFileString("/proc/net/nf_conntrack"); raw != "" {
		for _, line := range strings.Split(raw, "\n") {
			if strings.TrimSpace(line) != "" {
				ctCount++
			}
		}
	}
	if v, ok := readIntFile("/proc/sys/net/netfilter/nf_conntrack_max"); ok {
		ctMax = v
	}
	ctPct := 0.0
	if ctMax > 0 {
		ctPct = round1(float64(ctCount) / float64(ctMax) * 100)
	}

	snap.System = SystemInfo{
		Load:          load,
		CPUUsagePct:   cpuPct,
		CPUPerCorePct: perCore,
		Memory:        mem,
		Storage:       diskUsage("/"),
		Conntrack:     ConntrackInfo{Count: ctCount, Max: ctMax, UsagePct: ctPct},
		SockStat:      parseSockStat(readFileString("/proc/net/sockstat")),
	}

	// ---------- HNAT / PPE ----------
	snap.HNAT = collectHNAT()

	// ---------- WiFi + 终端 ----------
	wifiList, stations := collectWifi()
	snap.Wifi = wifiList

	// ---------- 端口与流量 ----------
	snap.Ports = collectPorts(prevDev, curDev, dt, wifiList, snap.WAN.Device, usbWANDevice)
	snap.Ports = append(snap.Ports, collectSwitchPorts(snap.Ports)...)

	// ---------- 终端列表 ----------
	snap.Clients = collectClients(stations, lanIP)

	// ---------- Mesh（单机占位） ----------
	clientCount := 0
	for _, c := range snap.Clients {
		if c.Online {
			clientCount++
		}
	}
	snap.Mesh = MeshInfo{
		Supported: false,
		Standard:  "OpenWrt / QWRT 单机",
		Controller: ControllerInfo{
			ID:        "ctrl-" + firstNonEmpty(mac, hostname),
			Name:      firstNonEmpty(hostname, model, "OpenWrt"),
			Model:     strings.TrimSpace(firstNonEmpty(model, board.BoardName)),
			IP:        lanIP,
			Status:    "online",
			Backhaul:  "本地",
			Clients:   clientCount,
			UptimeSec: uptimeSec,
		},
		Agents: []map[string]any{},
	}

	return snap
}

func collectWAN(ifaces map[string]any) WANInfo {
	info := WANInfo{Interface: "wan", Status: "unknown", DNS: make([]string, 0)}
	var chosen map[string]any
	var chosenName string
	if it, ok := ifaces["wan"]; ok {
		chosen, _ = it.(map[string]any)
		chosenName = "wan"
	}
	// 主 WAN 未启动或不可用时，回退到已启用的 USB_WAN / 其他 wan 接口（如 USB_WAN）。
	if chosen == nil {
		names := make([]string, 0, len(ifaces))
		for n := range ifaces {
			names = append(names, n)
		}
		sort.Strings(names)
		for _, n := range names {
			low := strings.ToLower(n)
			if n != "wan" && low != "wan6" && strings.Contains(low, "wan") {
				chosen, _ = ifaces[n].(map[string]any)
				chosenName = n
				break
			}
		}
	} else {
		ip, _, _, _, _, up, _ := extractInterfaceInfo(chosen)
		if !up || ip == "" {
			names := make([]string, 0, len(ifaces))
			for n := range ifaces {
				names = append(names, n)
			}
			sort.Strings(names)
			for _, n := range names {
				low := strings.ToLower(n)
				if n == "wan" || low == "wan6" || !strings.Contains(low, "wan") {
					continue
				}
				if it, ok := ifaces[n].(map[string]any); ok {
					cip, _, _, _, _, cup, _ := extractInterfaceInfo(it)
					if cup && cip != "" {
						chosen = it
						chosenName = n
						break
					}
				}
			}
		}
	}
	if chosen == nil {
		info.Status = "disconnected"
		info.Note = "未找到 WAN 接口（当前可能是单 LAN / 旁路由模式）"
		return info
	}
	ip, proto, device, gateway, dns, up, uptime := extractInterfaceInfo(chosen)
	info.Interface = chosenName
	info.Proto = proto
	info.IP = ip
	info.Device = device
	info.Gateway = gateway
	if dns != nil {
		info.DNS = dns
	}
	info.UptimeSec = uptime
	if up && ip != "" {
		info.Status = "connected"
		info.Internet = gateway != ""
	} else {
		info.Status = "disconnected"
	}
	return info
}

func collectHNAT() HNATInfo {
	data, err := os.ReadFile("/sys/kernel/debug/hnat/hnat_stats")
	if err != nil {
		return HNATInfo{
			Supported: false,
			PPE:       make([]PPEInfo, 0),
			Note:      "未找到 /sys/kernel/debug/hnat/hnat_stats（未启用 HNAT 硬件加速驱动）",
		}
	}
	ppeCount, ppe := parseHNATStats(string(data))
	if len(ppe) == 0 {
		return HNATInfo{
			Supported: false,
			PPE:       make([]PPEInfo, 0),
			Note:      "hnat_stats 内容为空或格式不匹配",
		}
	}
	enabled := false
	hookPath := "/sys/kernel/debug/hnat/hook_toggle"
	if hook, err := os.ReadFile(hookPath); err == nil {
		enabled = strings.TrimSpace(string(hook)) != "0"
	} else if hwacc := readFileString("/etc/config/hwacc"); hwacc != "" {
		for _, sec := range parseUCI(hwacc) {
			if v, ok := sec["enabled"]; ok {
				enabled = parseUCITrue(v)
			}
		}
	}
	return HNATInfo{
		Supported: true,
		Enabled:   enabled,
		PPECount:  ppeCount,
		PPE:       ppe,
	}
}

func securityFromEncryption(enc string) string {
	e := strings.ToLower(strings.TrimSpace(enc))
	if e == "" || e == "none" || e == "open" {
		return "开放"
	}
	switch {
	case strings.Contains(e, "sae") && strings.Contains(e, "psk"):
		return "WPA2/WPA3-SAE"
	case strings.Contains(e, "sae"):
		return "WPA3-SAE"
	case strings.Contains(e, "wpa2") || e == "psk2" || strings.HasPrefix(e, "psk2+"):
		return "WPA2-PSK"
	case strings.Contains(e, "wpa3"):
		return "WPA3"
	case e == "psk" || strings.HasPrefix(e, "psk+"):
		return "WPA-PSK"
	case strings.Contains(e, "wep"):
		return "WEP"
	default:
		return enc
	}
}

func collectWifi() ([]WifiInfo, []stationInfo) {
	wifiList := make([]WifiInfo, 0)
	allStations := make([]stationInfo, 0)

	out, _, err := runCommand(4*time.Second, "wifi", "status")
	if err != nil || strings.TrimSpace(out) == "" {
		return wifiList, allStations
	}
	radios, err := parseWifiStatus([]byte(out))
	if err != nil {
		return wifiList, allStations
	}
	radioKeys := make([]string, 0, len(radios))
	for k := range radios {
		radioKeys = append(radioKeys, k)
	}
	sort.Strings(radioKeys)

	for _, rk := range radioKeys {
		radio := radios[rk]
		band := formatBand(radio.Config.Band)
		cfgChannel := jsonString(radio.Config.Channel)
		for _, iface := range radio.Interfaces {
			ifname := iface.Ifname
			if ifname == "" {
				continue
			}
			infoOut, _, _ := runCommand(2*time.Second, "iwinfo", ifname, "info")
			inf := parseIwinfoInfo(infoOut)

			assocOut, _, _ := runCommand(2*time.Second, "iwinfo", ifname, "assoclist")
			stations := parseAssocList(assocOut)
			ssid := firstNonEmpty(inf.ESSID, iface.Config.SSID)
			known := map[string]bool{}
			for i := range stations {
				stations[i].Ifname = ifname
				stations[i].Band = band
				stations[i].SSID = ssid
				known[stations[i].MAC] = true
			}
			// 合并 wifi status 自带 stations（可能包含关联信息）
			for _, sm := range iface.Stations {
				mac := normalizeMAC(jsonString(sm["mac"]))
				if mac == "" {
					mac = normalizeMAC(jsonString(sm["addr"]))
				}
				if mac == "" || known[mac] {
					continue
				}
				st := stationInfo{MAC: mac, Ifname: ifname, Band: band, SSID: ssid}
				if v, ok := sm["signal"]; ok {
					rssi := jsonInt(v)
					st.RSSIDbm = &rssi
				}
				known[mac] = true
				stations = append(stations, st)
			}
			allStations = append(allStations, stations...)

			enabled := !radio.Disabled && !iface.Config.Disabled
			security := ""
			if inf.Encryption != "" {
				security = securityFromEncryption(inf.Encryption)
			} else if iface.Config.Encryption != "" {
				security = securityFromEncryption(iface.Config.Encryption)
			}
			if security == "" {
				security = "开放"
			}
			w := WifiInfo{
				Band:        band,
				Device:      rk,
				Ifname:      ifname,
				SSID:        ssid,
				Enabled:     enabled,
				Channel:     firstNonEmpty(inf.Channel, cfgChannel),
				Width:       firstNonEmpty(inf.Width, radio.Config.HtMode),
				Security:    security,
				Clients:     len(stations),
				TxPowerDbm:  inf.TxPowerDbm,
				BitrateMbps: inf.BitrateMbps,
				Mode:        inf.Mode,
			}
			wifiList = append(wifiList, w)
		}
	}
	return wifiList, allStations
}

func collectPorts(prevDev, curDev map[string]netCounters, dt float64, wifiList []WifiInfo, wanDevice string, usbWANDevice string) []PortInfo {
	ports := make([]PortInfo, 0)
	wifiByIf := map[string]WifiInfo{}
	for _, w := range wifiList {
		wifiByIf[w.Ifname] = w
	}

	want := []string{"lan1", "lan2", "lan3", "wan", "eth0", "br-lan"}
	// WAN 可能使用独立以太网口（如 ZBT WE826-Q 的 eth1），而不是名为 wan 的接口。
	// 带 "." 的是交换机 VLAN 子接口，物理 WAN 口由 swconfig 端口映射负责，避免重复展示。
	if wanDevice != "" && !strings.Contains(wanDevice, ".") {
		want = append(want, wanDevice)
	}
	if usbWANDevice != "" {
		want = append(want, usbWANDevice)
	}
	for _, w := range wifiList {
		want = append(want, w.Ifname)
	}
	seen := map[string]bool{}
	for _, name := range want {
		if seen[name] {
			continue
		}
		seen[name] = true
		base := "/sys/class/net/" + name
		if _, err := os.Stat(base); err != nil {
			continue
		}
		carrier := strings.TrimSpace(readFileString(base+"/carrier")) == "1"
		operstate := readFileString(base + "/operstate")
		link := "down"
		if carrier || operstate == "up" {
			link = "up"
		}
		var speedPtr *int
		if v, ok := readIntFile(base + "/speed"); ok && v > 0 {
			speedPtr = &v
		}
		duplex := readFileString(base + "/duplex")
		if duplex == "unknown" {
			duplex = ""
		}
		mac := strings.ToUpper(readFileString(base + "/address"))
		ipv4 := ""
		if ifc, err := net.InterfaceByName(name); err == nil {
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

		cur := curDev[name]
		prev := prevDev[name]
		var rxRate, txRate uint64
		if dt > 0 {
			rxRate = calcRateBps(prev.RxBytes, cur.RxBytes, dt)
			txRate = calcRateBps(prev.TxBytes, cur.TxBytes, dt)
		}

		kind := "other"
		label := name
		isUSBWAN := (usbWANDevice != "" && name == usbWANDevice) || isUSBNetName(name)
		switch {
		case isUSBWAN:
			kind = "usb_wan"
			if usbWANDevice != "" && name == usbWANDevice {
				label = "USB_WAN"
			} else {
				label = "USB_WAN (" + name + ")"
			}
			if speedPtr == nil {
				speedPtr = readUSBWANSpeed(name)
			}
		case wanDevice != "" && name == wanDevice:
			kind = "wan"
			label = "WAN"
		case strings.HasPrefix(name, "lan"):
			kind = "lan"
			label = strings.ToUpper(name)
		case name == "wan":
			kind = "wan"
			label = "WAN"
		case strings.HasPrefix(name, "eth"):
			kind = "cpu"
			label = "CPU 内部口 (" + name + ")"
		case strings.HasPrefix(name, "br-"):
			kind = "bridge"
			label = "LAN 网桥 (" + name + ")"
		default:
			if w, ok := wifiByIf[name]; ok {
				kind = "wifi"
				label = w.Band + " Wi-Fi (" + name + ")"
			}
		}

		p := PortInfo{
			Name:      name,
			Label:     label,
			Kind:      kind,
			Link:      link,
			Carrier:   carrier,
			SpeedMbps: speedPtr,
			Duplex:    duplex,
			MAC:       mac,
			IPv4:      ipv4,
			RxBytes:   cur.RxBytes,
			TxBytes:   cur.TxBytes,
			RxPackets: cur.RxPackets,
			TxPackets: cur.TxPackets,
			RxErrs:    cur.RxErrs,
			TxErrs:    cur.TxErrs,
			RxRateBps: rxRate,
			TxRateBps: txRate,
		}
		if w, ok := wifiByIf[name]; ok {
			p.SSID = w.SSID
			if w.BitrateMbps != nil {
				v := int(*w.BitrateMbps)
				p.WirelessRateMbps = &v
			}
		}
		ports = append(ports, p)
	}
	return ports
}

// parseBridgeMACs 解析 `brctl showmacs br-lan`，返回 MAC -> 网桥端口号。
func parseBridgeMACs(data string) map[string]int {
	out := map[string]int{}
	for _, line := range strings.Split(data, "\n") {
		fields := strings.Fields(line)
		if len(fields) < 4 {
			continue
		}
		portNo, err := strconv.Atoi(fields[0])
		if err != nil {
			continue
		}
		if fields[2] != "no" {
			continue
		}
		mac := normalizeMAC(fields[1])
		if mac == "" {
			continue
		}
		out[mac] = portNo
	}
	return out
}

func isWiredBridgePort(name string) bool {
	return strings.HasPrefix(name, "lan") || strings.HasPrefix(name, "eth")
}

// collectWiredPortInfo 将网桥 MAC 表映射到物理 LAN 网口，并读取各网口协商速率。
func collectWiredPortInfo() (map[string]string, map[string]int) {
	portNoToIf := map[int]string{}
	portSpeed := map[string]int{}
	paths, _ := filepath.Glob("/sys/class/net/br-lan/brif/*/port_no")
	for _, path := range paths {
		ifname := filepath.Base(filepath.Dir(path))
		if !isWiredBridgePort(ifname) {
			continue
		}
		raw := strings.TrimSpace(readFileString(path))
		portNo, err := strconv.ParseInt(raw, 0, 32)
		if err != nil {
			continue
		}
		portNoToIf[int(portNo)] = ifname
		if speed, ok := readIntFile("/sys/class/net/" + ifname + "/speed"); ok && speed > 0 {
			portSpeed[ifname] = speed
		}
	}
	macToPort := map[string]string{}
	out, _, err := runCommand(1500*time.Millisecond, "brctl", "showmacs", "br-lan")
	if err == nil && out != "" {
		for mac, portNo := range parseBridgeMACs(out) {
			if name := portNoToIf[portNo]; name != "" {
				macToPort[mac] = name
			}
		}
	}
	// swconfig 交换机设备（如 QCA9533）的终端挂接端口与协商速率从 ARL 表补齐。
	if swMacToPort, swPortSpeed := collectSwitchWiredMap(); len(swMacToPort) > 0 {
		for mac, label := range swMacToPort {
			macToPort[mac] = label
		}
		for label, speed := range swPortSpeed {
			portSpeed[label] = speed
		}
	}
	return macToPort, portSpeed
}

func soleActiveWiredPort(portSpeed map[string]int) string {
	active := ""
	for name, speed := range portSpeed {
		if speed <= 0 || strings.TrimSpace(readFileString("/sys/class/net/"+name+"/carrier")) != "1" {
			continue
		}
		if active != "" {
			return ""
		}
		active = name
	}
	return active
}

func collectClients(stations []stationInfo, lanIP string) []ClientInfo {
	clientMap := map[string]*ClientInfo{}
	ensure := func(mac string) *ClientInfo {
		if c, ok := clientMap[mac]; ok {
			return c
		}
		c := &ClientInfo{MAC: mac, Online: true}
		clientMap[mac] = c
		return c
	}

	// DHCP 租约只用于补全在线终端的 IP / 主机名，不能仅凭未过期租约判定在线。
	leaseByMAC := map[string]dhcpLease{}
	leasesRaw := readFileString("/tmp/dhcp.leases")
	if leasesRaw == "" {
		leasesRaw = readFileString("/var/dhcp.leases")
	}
	for _, l := range parseDHCPLeases(leasesRaw) {
		mac := normalizeMAC(l.MAC)
		if mac == "" {
			continue
		}
		leaseByMAC[mac] = l
	}

	staticHosts := parseStaticHostsConfig(readFileString("/etc/config/dhcp"))

	stationByMAC := map[string]stationInfo{}
	for _, st := range stations {
		mac := normalizeMAC(st.MAC)
		if mac == "" {
			continue
		}
		stationByMAC[mac] = st
		c := ensure(mac)
		c.Online = true
		c.Wired = false
		c.Ifname = st.Ifname
		c.RSSIDbm = st.RSSIDbm
		c.RxRateMbps = st.RxRateMbps
		c.TxRateMbps = st.TxRateMbps
		if st.Band != "" {
			c.Connection = fmt.Sprintf("%s Wi-Fi (%s)", st.Band, st.Ifname)
		} else {
			c.Connection = fmt.Sprintf("Wi-Fi (%s)", st.Ifname)
		}
	}

	// 完整 ARP 条目才视为活跃的有线终端；租约-only 的离线设备不再计入客户端列表。
	wiredPortByMAC, wiredPortSpeed := collectWiredPortInfo()
	fallbackWiredPort := soleActiveWiredPort(wiredPortSpeed)
	for _, a := range parseARP(readFileString("/proc/net/arp")) {
		if !a.Complete {
			continue
		}
		// 只保留 LAN 网桥侧 ARP，过滤 WAN 上联网段的主机。
		if a.Device != "" && !strings.HasPrefix(a.Device, "br-") {
			continue
		}
		mac := normalizeMAC(a.MAC)
		if mac == "" {
			continue
		}
		c := ensure(mac)
		if c.IP == "" {
			c.IP = a.IP
		}
		c.Online = true
		if _, isWifi := stationByMAC[mac]; !isWifi {
			c.Wired = true
			port := wiredPortByMAC[mac]
			if port == "" {
				port = fallbackWiredPort
			}
			if port != "" {
				c.Ifname = port
				c.Connection = fmt.Sprintf("有线 (%s)", port)
				if speed := wiredPortSpeed[port]; speed > 0 {
					c.TxRateMbps = float64(speed)
					c.RxRateMbps = float64(speed)
				}
			} else {
				if c.Connection == "" {
					c.Connection = "有线 (br-lan)"
				}
				if c.Ifname == "" {
					c.Ifname = a.Device
				}
			}
		}
	}

	for mac, c := range clientMap {
		if l, ok := leaseByMAC[mac]; ok {
			if c.IP == "" {
				c.IP = l.IP
			}
			if c.Name == "" {
				c.Name = l.Hostname
			}
		}
		if _, ok := staticHosts[mac]; ok {
			c.Bound = true
		}
	}

	updateClientTraffic(clientMap, lanIP)

	out := make([]ClientInfo, 0, len(clientMap))
	for _, c := range clientMap {
		out = append(out, *c)
	}
	sort.Slice(out, func(i, j int) bool {
		ipI, ipJ := net.ParseIP(out[i].IP).To4(), net.ParseIP(out[j].IP).To4()
		if ipI != nil && ipJ != nil && string(ipI) != string(ipJ) {
			return string(ipI) < string(ipJ)
		}
		if (ipI == nil) != (ipJ == nil) {
			return ipI != nil
		}
		return out[i].MAC < out[j].MAC
	})
	return out
}
