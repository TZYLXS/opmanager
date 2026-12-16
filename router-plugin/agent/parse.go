package main

import (
	"bytes"
	"encoding/json"
	"math"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

func round1(v float64) float64 {
	return math.Round(v*10) / 10
}

func round2(v float64) float64 {
	return math.Round(v*100) / 100
}

func fileExists(path string) bool {
	_, err := osStat(path)
	return err == nil
}

// ---------- 系统基础解析 ----------

// parseOpenwrtRelease 解析 /etc/openwrt_release 的 KEY='value'。
func parseOpenwrtRelease(data string) map[string]string {
	out := map[string]string{}
	for _, line := range strings.Split(data, "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		idx := strings.Index(line, "=")
		if idx <= 0 {
			continue
		}
		key := strings.TrimSpace(line[:idx])
		val := strings.TrimSpace(line[idx+1:])
		if len(val) >= 2 && ((val[0] == '\'' && val[len(val)-1] == '\'') || (val[0] == '"' && val[len(val)-1] == '"')) {
			val = val[1 : len(val)-1]
		}
		out[key] = val
	}
	return out
}

// parseMeminfo 解析 /proc/meminfo，返回 KB 值（未乘 1024）。
func parseMeminfo(data string) map[string]int64 {
	out := map[string]int64{}
	for _, line := range strings.Split(data, "\n") {
		parts := strings.SplitN(line, ":", 2)
		if len(parts) != 2 {
			continue
		}
		fields := strings.Fields(parts[1])
		if len(fields) == 0 {
			continue
		}
		if v, err := strconv.ParseInt(fields[0], 10, 64); err == nil {
			out[strings.TrimSpace(parts[0])] = v
		}
	}
	return out
}

func buildMemoryInfo(mem map[string]int64) MemoryInfo {
	kb := func(key string) int64 { return mem[key] * 1024 }
	total := kb("MemTotal")
	available := kb("MemAvailable")
	free := kb("MemFree")
	buffers := kb("Buffers")
	cached := kb("Cached")
	if available <= 0 {
		available = free + buffers + cached
	}
	used := total - available
	if used < 0 {
		used = 0
	}
	pct := 0.0
	if total > 0 {
		pct = float64(used) / float64(total) * 100
	}
	return MemoryInfo{
		Total:     total,
		Used:      used,
		Available: available,
		Free:      free,
		Buffers:   buffers,
		Cached:    cached,
		SwapTotal: kb("SwapTotal"),
		SwapFree:  kb("SwapFree"),
		UsagePct:  round1(pct),
	}
}

func parseLoadavg(data string) []float64 {
	fields := strings.Fields(data)
	out := make([]float64, 0, 3)
	for i := 0; i < len(fields) && i < 3; i++ {
		if v, err := strconv.ParseFloat(fields[i], 64); err == nil {
			out = append(out, round2(v))
		}
	}
	return out
}

type cpuTimes struct {
	total uint64
	idle  uint64
}

// parseCPUTimes 解析 /proc/stat：返回汇总与每核时间。
func parseCPUTimes(data string) (cpuTimes, []cpuTimes) {
	var agg cpuTimes
	var cores []cpuTimes
	for _, line := range strings.Split(data, "\n") {
		if !strings.HasPrefix(line, "cpu") {
			continue
		}
		fields := strings.Fields(line)
		if len(fields) < 5 {
			continue
		}
		var sum, idleAll uint64
		for i := 1; i < len(fields) && i <= 8; i++ {
			v, _ := strconv.ParseUint(fields[i], 10, 64)
			sum += v
			if i == 4 || i == 5 { // idle + iowait
				idleAll += v
			}
		}
		ct := cpuTimes{total: sum, idle: idleAll}
		if fields[0] == "cpu" {
			agg = ct
		} else {
			cores = append(cores, ct)
		}
	}
	return agg, cores
}

func cpuUsagePercent(prev, cur cpuTimes) float64 {
	if cur.total <= prev.total {
		return 0
	}
	dt := cur.total - prev.total
	var di uint64
	if cur.idle >= prev.idle {
		di = cur.idle - prev.idle
	}
	if di > dt {
		di = dt
	}
	return round1(float64(dt-di) / float64(dt) * 100)
}

func calcCPUUsage(prevAgg cpuTimes, prevCores []cpuTimes, curAgg cpuTimes, curCores []cpuTimes) (float64, []float64) {
	usage := cpuUsagePercent(prevAgg, curAgg)
	per := make([]float64, 0, len(curCores))
	for i := range curCores {
		if i < len(prevCores) {
			per = append(per, cpuUsagePercent(prevCores[i], curCores[i]))
		} else {
			per = append(per, 0)
		}
	}
	return usage, per
}

// ---------- 网卡 / 流量 ----------

type netCounters struct {
	RxBytes   uint64
	RxPackets uint64
	RxErrs    uint64
	RxDrop    uint64
	TxBytes   uint64
	TxPackets uint64
	TxErrs    uint64
	TxDrop    uint64
}

func parseProcNetDev(data string) map[string]netCounters {
	out := map[string]netCounters{}
	for _, line := range strings.Split(data, "\n") {
		idx := strings.Index(line, ":")
		if idx <= 0 {
			continue
		}
		name := strings.TrimSpace(line[:idx])
		if name == "" {
			continue
		}
		fields := strings.Fields(line[idx+1:])
		if len(fields) < 12 {
			continue
		}
		num := func(i int) uint64 {
			v, _ := strconv.ParseUint(fields[i], 10, 64)
			return v
		}
		out[name] = netCounters{
			RxBytes:   num(0),
			RxPackets: num(1),
			RxErrs:    num(2),
			RxDrop:    num(3),
			TxBytes:   num(8),
			TxPackets: num(9),
			TxErrs:    num(10),
			TxDrop:    num(11),
		}
	}
	return out
}

func calcRateBps(prev, cur uint64, seconds float64) uint64 {
	if seconds <= 0 || cur <= prev {
		return 0
	}
	return uint64(math.Round(float64(cur-prev) * 8 / seconds))
}

// ---------- 连接数 ----------

func parseSockStat(data string) SockStatInfo {
	var out SockStatInfo
	for _, line := range strings.Split(data, "\n") {
		fields := strings.Fields(line)
		if len(fields) < 2 {
			continue
		}
		kv := map[string]int{}
		for i := 1; i+1 < len(fields); i += 2 {
			if v, err := strconv.Atoi(fields[i+1]); err == nil {
				kv[strings.TrimSuffix(fields[i], ":")] = v
			}
		}
		switch fields[0] {
		case "TCP:":
			out.TCPInUse = kv["inuse"]
			out.TCPTimeWait = kv["tw"]
		case "UDP:":
			out.UDPInUse = kv["inuse"]
		}
	}
	return out
}

// ---------- DHCP / ARP / 无线终端 ----------

type dhcpLease struct {
	Expiry   int64
	MAC      string
	IP       string
	Hostname string
	ClientID string
}

func normalizeMAC(raw string) string {
	s := strings.ToUpper(strings.TrimSpace(raw))
	s = strings.ReplaceAll(s, "-", ":")
	parts := strings.Split(s, ":")
	if len(parts) != 6 {
		// 也接受 12 位十六进制
		clean := strings.NewReplacer(":", "", "-", "", ".", "").Replace(s)
		if len(clean) == 12 {
			var b strings.Builder
			for i := 0; i < 12; i += 2 {
				if i > 0 {
					b.WriteByte(':')
				}
				b.WriteString(clean[i : i+2])
			}
			s = b.String()
			parts = strings.Split(s, ":")
		}
	}
	if len(parts) != 6 {
		return ""
	}
	for _, p := range parts {
		if len(p) != 2 {
			return ""
		}
		if _, err := strconv.ParseUint(p, 16, 8); err != nil {
			return ""
		}
	}
	return s
}

func parseDHCPLeases(data string) []dhcpLease {
	var out []dhcpLease
	for _, line := range strings.Split(data, "\n") {
		fields := strings.Fields(line)
		if len(fields) < 4 {
			continue
		}
		expiry, _ := strconv.ParseInt(fields[0], 10, 64)
		mac := normalizeMAC(fields[1])
		if mac == "" {
			continue
		}
		host := fields[3]
		if host == "*" {
			host = ""
		}
		clientID := ""
		if len(fields) >= 5 {
			clientID = fields[4]
		}
		out = append(out, dhcpLease{
			Expiry:   expiry,
			MAC:      mac,
			IP:       fields[2],
			Hostname: host,
			ClientID: clientID,
		})
	}
	return out
}

type arpEntry struct {
	IP       string
	MAC      string
	Device   string
	Complete bool
}

func parseARP(data string) []arpEntry {
	var out []arpEntry
	for i, line := range strings.Split(data, "\n") {
		if i == 0 || strings.TrimSpace(line) == "" {
			continue
		}
		fields := strings.Fields(line)
		if len(fields) < 6 {
			continue
		}
		mac := normalizeMAC(fields[3])
		if mac == "" || mac == "00:00:00:00:00:00" {
			continue
		}
		flags, _ := strconv.ParseUint(fields[2], 0, 32)
		out = append(out, arpEntry{
			IP:       fields[0],
			MAC:      mac,
			Device:   fields[5],
			Complete: flags&0x2 != 0,
		})
	}
	return out
}

// parseStaticHostsConfig 从 /etc/config/dhcp 中解析 config host 静态绑定，返回 MAC -> IP。
func parseStaticHostsConfig(data string) map[string]string {
	out := map[string]string{}
	inHost := false
	macs := []string{}
	ip := ""
	flush := func() {
		if ip != "" {
			for _, m := range macs {
				if m != "" {
					out[m] = ip
				}
			}
		}
		macs = nil
		ip = ""
	}
	for _, rawLine := range strings.Split(data, "\n") {
		line := strings.TrimSpace(rawLine)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		if strings.HasPrefix(line, "config ") {
			flush()
			fields := strings.Fields(line)
			inHost = len(fields) >= 2 && fields[1] == "host"
			continue
		}
		if !inHost {
			continue
		}
		if !strings.HasPrefix(line, "option ") && !strings.HasPrefix(line, "list ") {
			continue
		}
		parts := strings.SplitN(line, " ", 3)
		if len(parts) < 3 {
			continue
		}
		key := strings.TrimSpace(parts[1])
		val := strings.Trim(strings.TrimSpace(parts[2]), `"'`)
		switch key {
		case "mac":
			for _, item := range strings.Fields(val) {
				if m := normalizeMAC(item); m != "" {
					macs = append(macs, m)
				}
			}
		case "ip":
			ip = strings.TrimSpace(val)
		}
	}
	flush()
	return out
}

type iwinfoData struct {
	ESSID       string
	Mode        string
	Channel     string
	Width       string
	TxPowerDbm  *int
	BitrateMbps *float64
	Encryption  string
	AccessPoint string
}

var (
	reESSID    = regexp.MustCompile(`ESSID:\s*"?([^"]*)"?`)
	reModeChan = regexp.MustCompile(`Mode:\s*(\S+)\s+Channel:\s*(\S+)(?:.*?HT Mode:\s*(\S+))?`)
	reTxPower  = regexp.MustCompile(`Tx-Power:\s*(-?\d+)\s*dBm`)
	reBitRate  = regexp.MustCompile(`Bit Rate:\s*([\d.]+)\s*MBit/s`)
	reEncrypt  = regexp.MustCompile(`Encryption:\s*(.+?)\s*$`)
	reAccessPt = regexp.MustCompile(`Access Point:\s*([0-9A-Fa-f:]{17})`)
)

func parseIwinfoInfo(data string) iwinfoData {
	var out iwinfoData
	for _, line := range strings.Split(data, "\n") {
		trimmed := strings.TrimSpace(line)
		if m := reESSID.FindStringSubmatch(trimmed); m != nil && out.ESSID == "" {
			out.ESSID = strings.TrimSpace(m[1])
		}
		if m := reModeChan.FindStringSubmatch(trimmed); m != nil {
			out.Mode = m[1]
			out.Channel = m[2]
			if len(m) > 3 {
				out.Width = m[3]
			}
		}
		if m := reTxPower.FindStringSubmatch(trimmed); m != nil {
			v, _ := strconv.Atoi(m[1])
			out.TxPowerDbm = &v
		}
		if m := reBitRate.FindStringSubmatch(trimmed); m != nil {
			v, _ := strconv.ParseFloat(m[1], 64)
			out.BitrateMbps = &v
		}
		if m := reEncrypt.FindStringSubmatch(trimmed); m != nil && out.Encryption == "" {
			out.Encryption = strings.TrimSpace(m[1])
		}
		if m := reAccessPt.FindStringSubmatch(trimmed); m != nil {
			out.AccessPoint = m[1]
		}
	}
	return out
}

type stationInfo struct {
	MAC        string
	RSSIDbm    *int
	RxRateMbps float64
	TxRateMbps float64
	Ifname     string
	Band       string
	SSID       string
}

var (
	reStationLine = regexp.MustCompile(`^([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\s+(-?\d+)\s*dBm`)
	reRxRate      = regexp.MustCompile(`RX:\s*([\d.]+)\s*MBit/s`)
	reTxRate      = regexp.MustCompile(`TX:\s*([\d.]+)\s*MBit/s`)
)

func parseAssocList(data string) []stationInfo {
	var out []stationInfo
	idx := map[string]int{}
	var cur *stationInfo
	for _, rawLine := range strings.Split(data, "\n") {
		trimmed := strings.TrimSpace(rawLine)
		if m := reStationLine.FindStringSubmatch(trimmed); m != nil {
			mac := normalizeMAC(m[1])
			if mac == "" {
				continue
			}
			rssi, _ := strconv.Atoi(m[2])
			if i, ok := idx[mac]; ok {
				cur = &out[i]
			} else {
				st := stationInfo{MAC: mac, RSSIDbm: &rssi}
				out = append(out, st)
				idx[mac] = len(out) - 1
				cur = &out[len(out)-1]
			}
			(*cur).RSSIDbm = &rssi
			continue
		}
		if cur == nil {
			continue
		}
		if m := reRxRate.FindStringSubmatch(trimmed); m != nil {
			v, _ := strconv.ParseFloat(m[1], 64)
			cur.RxRateMbps = v
		}
		if m := reTxRate.FindStringSubmatch(trimmed); m != nil {
			v, _ := strconv.ParseFloat(m[1], 64)
			cur.TxRateMbps = v
		}
	}
	return out
}

// wifi status JSON 结构（OpenWrt /sbin/wifi status 输出）
type wifiStatusRadio struct {
	Up       bool `json:"up"`
	Disabled bool `json:"disabled"`
	Config   struct {
		Band    string `json:"band"`
		Channel any    `json:"channel"`
		HtMode  string `json:"htmode"`
	} `json:"config"`
	Interfaces []struct {
		Section string `json:"section"`
		Ifname  string `json:"ifname"`
		Config  struct {
			SSID       string   `json:"ssid"`
			Encryption string   `json:"encryption"`
			Mode       string   `json:"mode"`
			Disabled   bool     `json:"disabled"`
			Network    []string `json:"network"`
		} `json:"config"`
		Stations []map[string]any `json:"stations"`
	} `json:"interfaces"`
}

func parseWifiStatus(data []byte) (map[string]wifiStatusRadio, error) {
	out := map[string]wifiStatusRadio{}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	if err := dec.Decode(&out); err != nil {
		return nil, err
	}
	return out, nil
}

func formatBand(raw string) string {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "2g", "2.4g", "2.4":
		return "2.4G"
	case "5g", "5":
		return "5G"
	case "6g", "6":
		return "6G"
	default:
		if raw == "" {
			return ""
		}
		return strings.ToUpper(raw)
	}
}

func normalizeBandToken(raw string) string {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "2.4g", "2.4", "2g", "24", "2":
		return "2g"
	case "5g", "5":
		return "5g"
	case "6g", "6":
		return "6g"
	default:
		return ""
	}
}

// ---------- HNAT / PPE ----------

var (
	rePPENum  = regexp.MustCompile(`PPE_NUM=(\d+)`)
	rePPEAll  = regexp.MustCompile(`ALL_PPE(\d+)=(\d+)`)
	rePPEBind = regexp.MustCompile(`BIND_PPE(\d+)=(\d+)`)
)

// parseHNATStats 解析 /sys/kernel/debug/hnat/hnat_stats。
// 例如：PPE_NUM=2 / ALL_PPE0=16384 / BIND_PPE0=0 / ALL_PPE1=16384 / BIND_PPE1=0
func parseHNATStats(data string) (int, []PPEInfo) {
	totals := map[int]int{}
	bounds := map[int]int{}
	ppeNum := 0
	if m := rePPENum.FindStringSubmatch(data); m != nil {
		ppeNum, _ = strconv.Atoi(m[1])
	}
	for _, m := range rePPEAll.FindAllStringSubmatch(data, -1) {
		id, _ := strconv.Atoi(m[1])
		v, _ := strconv.Atoi(m[2])
		totals[id] = v
	}
	for _, m := range rePPEBind.FindAllStringSubmatch(data, -1) {
		id, _ := strconv.Atoi(m[1])
		v, _ := strconv.Atoi(m[2])
		bounds[id] = v
	}
	if ppeNum <= 0 {
		for id := range totals {
			if id+1 > ppeNum {
				ppeNum = id + 1
			}
		}
	}
	ids := make([]int, 0, len(totals))
	for id := range totals {
		ids = append(ids, id)
	}
	sort.Ints(ids)
	out := make([]PPEInfo, 0, len(ids))
	for _, id := range ids {
		total := totals[id]
		bound := bounds[id]
		pct := 0.0
		if total > 0 {
			pct = float64(bound) / float64(total) * 100
		}
		out = append(out, PPEInfo{ID: id, Total: total, Bound: bound, UsagePct: round2(pct)})
	}
	return ppeNum, out
}

// ---------- 处理器/设备指纹 ----------

func formatSoCFromCompatible(compat string) string {
	parts := strings.Split(compat, "\x00")
	for _, part := range parts {
		part = strings.TrimSpace(part)
		if strings.HasPrefix(part, "mediatek,") {
			chip := strings.TrimPrefix(part, "mediatek,")
			return "MediaTek " + strings.ToUpper(chip)
		}
	}
	return ""
}

func parseCPUModel(data string) string {
	part := ""
	cpuModel := ""
	modelName := ""
	systemType := ""
	for _, line := range strings.Split(data, "\n") {
		key, val, ok := strings.Cut(line, ":")
		if !ok {
			continue
		}
		k := strings.ToLower(strings.TrimSpace(key))
		v := strings.TrimSpace(val)
		if v == "" {
			continue
		}
		switch k {
		case "cpu part":
			if part == "" {
				part = strings.ToLower(v)
			}
		case "cpu model":
			if cpuModel == "" {
				cpuModel = v
			}
		case "model name":
			if modelName == "" {
				modelName = v
			}
		case "system type":
			if systemType == "" {
				systemType = v
			}
		}
	}
	// MIPS（如 QCA9533 / ath79）：cpu model = MIPS 24Kc V7.4
	if cpuModel != "" {
		return cpuModel
	}
	if modelName != "" {
		return modelName
	}
	names := map[string]string{
		"0xd03": "Cortex-A53",
		"0xd04": "Cortex-A35",
		"0xd05": "Cortex-A55",
		"0xd07": "Cortex-A57",
		"0xd08": "Cortex-A72",
		"0xd09": "Cortex-A73",
		"0xd0b": "Cortex-A76",
		"0xd40": "Neoverse-V1",
		"0xd49": "Neoverse-N2",
	}
	if name, ok := names[part]; ok {
		return "ARMv8 " + name
	}
	if part != "" {
		return "ARMv8 Processor"
	}
	if systemType != "" {
		return systemType
	}
	return ""
}

func countCPUCores(cpuinfo string) int {
	n := 0
	for _, line := range strings.Split(cpuinfo, "\n") {
		if strings.HasPrefix(strings.TrimSpace(line), "processor") {
			n++
		}
	}
	return n
}

// ---------- 动作辅助 ----------

func parseInterfaceDump(data []byte) (map[string]any, error) {
	var dump struct {
		Interface []map[string]any `json:"interface"`
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	if err := dec.Decode(&dump); err != nil {
		return nil, err
	}
	res := map[string]any{}
	for _, it := range dump.Interface {
		name, _ := it["interface"].(string)
		if name != "" {
			res[name] = it
		}
	}
	return res, nil
}

func jsonString(v any) string {
	switch t := v.(type) {
	case string:
		return t
	case json.Number:
		return t.String()
	case float64:
		return strconv.FormatFloat(t, 'f', -1, 64)
	case bool:
		if t {
			return "1"
		}
		return "0"
	default:
		return ""
	}
}

func jsonBool(v any) bool {
	switch t := v.(type) {
	case bool:
		return t
	case string:
		return parseUCITrue(t)
	case json.Number:
		i, _ := t.Int64()
		return i != 0
	case float64:
		return t != 0
	default:
		return false
	}
}

func jsonInt(v any) int {
	switch t := v.(type) {
	case json.Number:
		i, _ := t.Int64()
		return int(i)
	case float64:
		return int(t)
	case int:
		return t
	case string:
		i, _ := strconv.Atoi(t)
		return i
	default:
		return 0
	}
}

// ipv4FromInterface 从 ubus network.interface dump 条目里提取信息。
func extractInterfaceInfo(it map[string]any) (ip, proto, device, gateway string, dns []string, up bool, uptime int) {
	if it == nil {
		return
	}
	ip = ""
	proto = jsonString(it["proto"])
	device = jsonString(it["l3_device"])
	if device == "" {
		device = jsonString(it["device"])
	}
	up = jsonBool(it["up"])
	uptime = jsonInt(it["uptime"])
	if arr, ok := it["ipv4-address"].([]any); ok && len(arr) > 0 {
		if first, ok := arr[0].(map[string]any); ok {
			ip = jsonString(first["address"])
		}
	}
	if arr, ok := it["route"].([]any); ok {
		for _, r := range arr {
			rm, ok := r.(map[string]any)
			if !ok {
				continue
			}
			gw := jsonString(rm["gateway"])
			if gw == "" {
				gw = jsonString(rm["nexthop"])
			}
			target := jsonString(rm["target"])
			mask := jsonInt(rm["mask"])
			if gw != "" && (target == "" || target == "0.0.0.0" || mask == 0) {
				gateway = gw
				break
			}
		}
	}
	dns = make([]string, 0)
	if arr, ok := it["dns-server"].([]any); ok {
		for _, d := range arr {
			if s := jsonString(d); s != "" {
				dns = append(dns, s)
			}
		}
	}
	return
}

// uciShowSection 是从 `uci show` 输出解析的 section。
type uciShowSection struct {
	Type string
	Opts map[string]string
}

type uciShowConfig struct {
	Order []string
	Secs  map[string]*uciShowSection
}

// splitUCIShowValues 解析 `uci show` 右侧的值：既支持单个字符串，也支持 list 的
// 'value1' 'value2' 形式，返回去引号后的多个值。
func splitUCIShowValues(rhs string) []string {
	vals := make([]string, 0, 1)
	var cur strings.Builder
	var quote byte
	started := false
	for i := 0; i < len(rhs); i++ {
		c := rhs[i]
		if quote != 0 {
			if c == quote {
				quote = 0
				started = true
			} else {
				cur.WriteByte(c)
			}
			continue
		}
		switch c {
		case '\'', '"':
			quote = c
			started = true
		case ' ', '\t':
			if started || cur.Len() > 0 {
				vals = append(vals, cur.String())
				cur.Reset()
				started = false
			}
		default:
			cur.WriteByte(c)
			started = true
		}
	}
	if started || cur.Len() > 0 {
		vals = append(vals, cur.String())
	}
	if len(vals) == 0 {
		return []string{""}
	}
	return vals
}

func parseUCIShow(data string) *uciShowConfig {
	res := &uciShowConfig{Secs: map[string]*uciShowSection{}}
	for _, line := range strings.Split(data, "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		lhs, rhs, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		lhs = strings.TrimSpace(lhs)
		rhs = strings.TrimSpace(rhs)
		vals := splitUCIShowValues(rhs)
		val := strings.Join(vals, " ")
		parts := strings.Split(lhs, ".")
		if len(parts) < 2 {
			continue
		}
		sec := parts[1]
		s := res.Secs[sec]
		if s == nil {
			s = &uciShowSection{Opts: map[string]string{}}
			res.Secs[sec] = s
			res.Order = append(res.Order, sec)
		}
		if len(parts) == 2 {
			s.Type = val
		} else if len(parts) >= 3 {
			s.Opts[parts[2]] = val
		}
	}
	return res
}

func bandFromRadio(sec *uciShowSection) string {
	if sec == nil {
		return ""
	}
	if b := normalizeBandToken(sec.Opts["band"]); b != "" {
		return b
	}
	hw := strings.ToLower(sec.Opts["hwmode"])
	if strings.HasPrefix(hw, "11a") || hw == "11ac" || hw == "11axa" {
		return "5g"
	}
	if strings.HasPrefix(hw, "11g") || hw == "11b" || hw == "11n" {
		return "2g"
	}
	return ""
}

func fmtError(err error) string {
	if err == nil {
		return ""
	}
	return err.Error()
}

func joinNonEmpty(parts []string, sep string) string {
	var out []string
	for _, p := range parts {
		if strings.TrimSpace(p) != "" {
			out = append(out, strings.TrimSpace(p))
		}
	}
	return strings.Join(out, sep)
}

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if strings.TrimSpace(v) != "" {
			return v
		}
	}
	return ""
}

func fmtIntPtr(v int) *int { return &v }

func fmtFloatPtr(v float64) *float64 { return &v }

func parseFloatDefault(s string, def float64) float64 {
	v, err := strconv.ParseFloat(strings.TrimSpace(s), 64)
	if err != nil {
		return def
	}
	return v
}
