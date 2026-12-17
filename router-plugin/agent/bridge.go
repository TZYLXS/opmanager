package main

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const bridgeDefaultPort = 8898

// BridgeNode 是局域网内一台已安装插件路由器的身份信息。
// 所有字段都不包含 token，可安全返回给 NAS 管理端。
type BridgeNode struct {
	ID           string `json:"id"`
	Name         string `json:"name"`
	Hostname     string `json:"hostname"`
	Model        string `json:"model"`
	SoC          string `json:"soc"`
	Arch         string `json:"arch"`
	Firmware     string `json:"firmware"`
	LANIP        string `json:"lan_ip"`
	LANMAC       string `json:"lan_mac"`
	LANCIDR      string `json:"lan_cidr"`
	BaseURL      string `json:"base_url,omitempty"`
	AgentVersion string `json:"agent_version,omitempty"`
}

type BridgeIdentityResponse struct {
	OK       bool       `json:"ok"`
	Service  string     `json:"service"`
	Version  string     `json:"version"`
	Identity BridgeNode `json:"identity"`
}

type BridgeScanInfo struct {
	Subnet       string `json:"subnet"`
	Candidates   int    `json:"candidates"`
	Reachable    int    `json:"reachable"`
	Authorized   int    `json:"authorized"`
	Unauthorized int    `json:"unauthorized"`
	DurationMs   int64  `json:"duration_ms"`
	Error        string `json:"error,omitempty"`
}

type BridgePeersResponse struct {
	OK      bool           `json:"ok"`
	Service string         `json:"service"`
	Version string         `json:"version"`
	Self    BridgeNode     `json:"self"`
	Peers   []BridgeNode   `json:"peers"`
	Scan    BridgeScanInfo `json:"scan"`
}

func bridgePort(cfg *Config) int {
	listen := strings.TrimSpace(cfg.Listen)
	if listen == "" {
		return bridgeDefaultPort
	}
	if _, portStr, err := net.SplitHostPort(listen); err == nil {
		if port, err := strconv.Atoi(portStr); err == nil && port > 0 && port <= 65535 {
			return port
		}
	}
	if idx := strings.LastIndex(listen, ":"); idx >= 0 {
		if port, err := strconv.Atoi(listen[idx+1:]); err == nil && port > 0 && port <= 65535 {
			return port
		}
	}
	return bridgeDefaultPort
}

// bridgeLANInfo 返回 br-lan（或后备 LAN 网卡）的 IPv4、网段与 MAC。
func bridgeLANInfo() (string, *net.IPNet, string) {
	names := []string{"br-lan", "br0", "lan"}
	for _, name := range names {
		ifc, err := net.InterfaceByName(name)
		if err != nil {
			continue
		}
		ip, ipnet := interfaceIPv4(ifc)
		if ip == nil || ipnet == nil {
			continue
		}
		mac := strings.ToUpper(ifc.HardwareAddr.String())
		return ip.String(), ipnet, mac
	}
	ifaces, err := net.Interfaces()
	if err != nil {
		return "", nil, ""
	}
	for _, ifc := range ifaces {
		if ifc.Flags&net.FlagUp == 0 || ifc.Flags&net.FlagLoopback != 0 {
			continue
		}
		lower := strings.ToLower(ifc.Name)
		if strings.HasPrefix(lower, "wan") || strings.HasPrefix(lower, "wwan") || lower == "lo" {
			continue
		}
		ip, ipnet := interfaceIPv4(&ifc)
		if ip == nil || ipnet == nil {
			continue
		}
		return ip.String(), ipnet, strings.ToUpper(ifc.HardwareAddr.String())
	}
	return "", nil, ""
}

func interfaceIPv4(ifc *net.Interface) (net.IP, *net.IPNet) {
	addrs, err := ifc.Addrs()
	if err != nil {
		return nil, nil
	}
	for _, addr := range addrs {
		var ip net.IP
		switch v := addr.(type) {
		case *net.IPNet:
			ip = v.IP
		case *net.IPAddr:
			ip = v.IP
		}
		ip4 := ip.To4()
		if ip4 == nil || ip4.IsLoopback() || ip4.IsLinkLocalUnicast() {
			continue
		}
		var network *net.IPNet
		switch v := addr.(type) {
		case *net.IPNet:
			network = &net.IPNet{IP: ip4.Mask(v.Mask), Mask: v.Mask}
		default:
			network = &net.IPNet{IP: ip4.Mask(net.CIDRMask(24, 32)), Mask: net.CIDRMask(24, 32)}
		}
		return ip4, network
	}
	return nil, nil
}

func collectBridgeNode(cfg *Config, baseURL string) BridgeNode {
	if isMerlinPlatform() {
		return collectMerlinBridgeNode(cfg, baseURL)
	}
	release := parseOpenwrtRelease(readFileString("/etc/openwrt_release"))
	var board boardResponse
	if out, _, err := runCommand(1500*time.Millisecond, "ubus", "call", "system", "board"); err == nil && out != "" {
		_ = json.Unmarshal([]byte(out), &board)
	}
	hostname := firstNonEmpty(board.Hostname, readFileString("/proc/sys/kernel/hostname"))
	model := firstNonEmpty(board.Model, readFileString("/proc/device-tree/model"))
	compat := readFileString("/proc/device-tree/compatible")
	soc := formatSoCFromCompatible(compat)
	distroID := firstNonEmpty(release["DISTRIB_ID"], board.Release.Distribution, "OpenWrt")
	distroVer := firstNonEmpty(release["DISTRIB_RELEASE"], board.Release.Version)
	desc := firstNonEmpty(release["DISTRIB_DESCRIPTION"], board.Release.Description, distroID)
	arch := firstNonEmpty(release["DISTRIB_ARCH"], board.Release.Target)
	firmware := strings.TrimSpace(desc)
	if distroVer != "" && !strings.Contains(firmware, distroVer) {
		firmware = strings.TrimSpace(firmware + " · " + strings.TrimSpace(distroID+" "+distroVer))
	}
	lanIP, ipnet, mac := bridgeLANInfo()
	if mac == "" {
		mac = strings.ToUpper(readFileString("/sys/class/net/br-lan/address"))
	}
	if mac == "" {
		if ifc, err := net.InterfaceByName("br-lan"); err == nil {
			mac = strings.ToUpper(ifc.HardwareAddr.String())
		}
	}
	cidr := ""
	if ipnet != nil {
		cidr = ipnet.String()
	}
	id := firstNonEmpty(strings.ReplaceAll(strings.ToUpper(mac), ":", ""), hostname, lanIP)
	name := firstNonEmpty(hostname, model, lanIP, "OpenWrt")
	return BridgeNode{
		ID:           id,
		Name:         name,
		Hostname:     hostname,
		Model:        model,
		SoC:          soc,
		Arch:         arch,
		Firmware:     firmware,
		LANIP:        lanIP,
		LANMAC:       mac,
		LANCIDR:      cidr,
		BaseURL:      baseURL,
		AgentVersion: Version,
	}
}

func (s *Server) handleBridgeIdentity(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "code": "method_not_allowed", "error": "只支持 GET"})
		return
	}
	node := collectBridgeNode(s.cfg, "")
	writeJSON(w, http.StatusOK, BridgeIdentityResponse{
		OK:       true,
		Service:  "openwrt-manager-agent",
		Version:  Version,
		Identity: node,
	})
}

func (s *Server) handleBridgePeers(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "code": "method_not_allowed", "error": "只支持 GET"})
		return
	}
	started := time.Now()
	lanIP, ipnet, _ := bridgeLANInfo()
	port := bridgePort(s.cfg)
	selfBase := ""
	if lanIP != "" {
		selfBase = "http://" + net.JoinHostPort(lanIP, strconv.Itoa(port))
	}
	self := collectBridgeNode(s.cfg, selfBase)
	peers, info := scanBridgePeers(s.cfg, self, lanIP, ipnet, port, started)
	writeJSON(w, http.StatusOK, BridgePeersResponse{
		OK:      true,
		Service: "openwrt-manager-agent",
		Version: Version,
		Self:    self,
		Peers:   peers,
		Scan:    info,
	})
}

func scanBridgePeers(cfg *Config, self BridgeNode, lanIP string, ipnet *net.IPNet, port int, started time.Time) ([]BridgeNode, BridgeScanInfo) {
	info := BridgeScanInfo{}
	finish := func() BridgeScanInfo {
		info.DurationMs = time.Since(started).Milliseconds()
		return info
	}
	ip := net.ParseIP(lanIP).To4()
	if ip == nil || ipnet == nil {
		info.Error = "未找到 LAN IPv4 地址，无法扫描局域网"
		return []BridgeNode{}, finish()
	}
	if self.LANCIDR != "" {
		info.Subnet = self.LANCIDR
	} else {
		info.Subnet = ipnet.String()
	}
	extra := make([]string, 0)
	for _, entry := range parseARP(readFileString("/proc/net/arp")) {
		if !entry.Complete || entry.IP == "" {
			continue
		}
		dev := strings.ToLower(entry.Device)
		if dev != "" && !strings.HasPrefix(dev, "br") && !strings.HasPrefix(dev, "lan") {
			continue
		}
		extra = append(extra, entry.IP)
	}
	candidates := bridgeCandidateIPs(ip, ipnet, extra)
	info.Candidates = len(candidates)
	if len(candidates) == 0 {
		return []BridgeNode{}, finish()
	}

	client := &http.Client{
		Timeout: 1200 * time.Millisecond,
		Transport: &http.Transport{
			DialContext: (&net.Dialer{Timeout: 350 * time.Millisecond}).DialContext,
			// 每台候选主机只请求一次，避免扫描时在路由器上残留大量 keep-alive 连接。
			DisableKeepAlives: true,
		},
	}
	type probeResult struct {
		node       BridgeNode
		reachable  bool
		authorized bool
	}
	workers := 32
	if len(candidates) < workers {
		workers = len(candidates)
	}
	jobs := make(chan string)
	results := make(chan probeResult, len(candidates))
	var wg sync.WaitGroup
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for host := range jobs {
				baseURL := "http://" + net.JoinHostPort(host, strconv.Itoa(port))
				node, reachable, authorized := probeBridgePeer(client, baseURL, cfg.Token)
				results <- probeResult{node: node, reachable: reachable, authorized: authorized}
			}
		}()
	}
	go func() {
		for _, host := range candidates {
			jobs <- host
		}
		close(jobs)
		wg.Wait()
		close(results)
	}()

	seen := map[string]bool{}
	if self.ID != "" {
		seen[self.ID] = true
	}
	if self.LANMAC != "" {
		seen[strings.ToUpper(self.LANMAC)] = true
	}
	peers := make([]BridgeNode, 0)
	for res := range results {
		if res.reachable {
			info.Reachable++
		}
		if !res.authorized {
			if res.node.ID == "" && res.reachable {
				info.Unauthorized++
			}
			continue
		}
		info.Authorized++
		node := res.node
		if node.ID == "" {
			node.ID = firstNonEmpty(strings.ReplaceAll(strings.ToUpper(node.LANMAC), ":", ""), node.LANIP, node.Hostname)
		}
		if node.ID == "" || node.ID == self.ID || seen[node.ID] {
			continue
		}
		if node.LANMAC != "" {
			macKey := strings.ToUpper(node.LANMAC)
			if seen[macKey] {
				continue
			}
			seen[macKey] = true
		}
		seen[node.ID] = true
		peers = append(peers, node)
	}
	sort.Slice(peers, func(i, j int) bool {
		return ipSortKey(peers[i].LANIP) < ipSortKey(peers[j].LANIP)
	})
	if len(peers) > 64 {
		peers = peers[:64]
	}
	return peers, finish()
}

func probeBridgePeer(client *http.Client, baseURL, token string) (BridgeNode, bool, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), 1200*time.Millisecond)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, strings.TrimRight(baseURL, "/")+"/api/v1/bridge/identity", nil)
	if err != nil {
		return BridgeNode{}, false, false
	}
	req.Header.Set("X-Agent-Token", token)
	req.Header.Set("Accept", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		return BridgeNode{}, false, false
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	if err != nil {
		return BridgeNode{}, true, false
	}
	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden || resp.StatusCode == http.StatusServiceUnavailable {
		return BridgeNode{}, true, false
	}
	if resp.StatusCode != http.StatusOK {
		return BridgeNode{}, true, false
	}
	var decoded BridgeIdentityResponse
	if err := json.Unmarshal(body, &decoded); err != nil {
		return BridgeNode{}, true, false
	}
	if !decoded.OK || decoded.Service != "openwrt-manager-agent" || decoded.Identity.ID == "" && decoded.Identity.LANIP == "" {
		return BridgeNode{}, true, false
	}
	node := decoded.Identity
	node.BaseURL = strings.TrimRight(baseURL, "/")
	if node.AgentVersion == "" {
		node.AgentVersion = decoded.Version
	}
	if node.Name == "" {
		node.Name = firstNonEmpty(node.Hostname, node.Model, node.LANIP, "OpenWrt")
	}
	return node, true, true
}

// bridgeCandidateIPs 生成需要探测的 IPv4 列表。
// 不超过 /24 的网段枚举全部主机；大于 /24 时只扫描本机所在 /24，并补充 ARP 表中的活跃地址，避免在低配路由器上扫全段。
func bridgeCandidateIPs(selfIP net.IP, ipnet *net.IPNet, extra []string) []string {
	ip4 := selfIP.To4()
	if ip4 == nil || ipnet == nil {
		return []string{}
	}
	mask := ipnet.Mask
	if len(mask) == net.IPv6len {
		mask = mask[12:]
	}
	ones, bits := mask.Size()
	if bits != 32 || len(mask) != net.IPv4len {
		return []string{}
	}
	if ones < 24 {
		mask = net.CIDRMask(24, 32)
		ones = 24
	}
	network := ip4.Mask(mask)
	base := binary.BigEndian.Uint32(network)
	size := uint32(1) << uint(32-ones)
	seen := map[uint32]bool{}
	selfKey := binary.BigEndian.Uint32(ip4)
	seen[selfKey] = true
	out := make([]uint32, 0, size)
	if size <= 2 {
		return []string{}
	}
	// /24 最多 254 个候选；网段更小时同样排除网络地址与广播地址。
	for i := base + 1; i < base+size-1; i++ {
		if !seen[i] {
			seen[i] = true
			out = append(out, i)
		}
	}
	for _, raw := range extra {
		ip := net.ParseIP(strings.TrimSpace(raw)).To4()
		if ip == nil || ip.IsLoopback() || ip.IsLinkLocalUnicast() {
			continue
		}
		key := binary.BigEndian.Uint32(ip)
		if !seen[key] {
			seen[key] = true
			out = append(out, key)
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i] < out[j] })
	res := make([]string, 0, len(out))
	for _, key := range out {
		buf := make([]byte, 4)
		binary.BigEndian.PutUint32(buf, key)
		res = append(res, net.IP(buf).String())
	}
	return res
}

func ipSortKey(ip string) uint32 {
	parsed := net.ParseIP(strings.TrimSpace(ip)).To4()
	if parsed == nil {
		return ^uint32(0)
	}
	return binary.BigEndian.Uint32(parsed)
}
