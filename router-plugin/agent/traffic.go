package main

import (
	"encoding/json"
	"net"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const trafficStatePath = "/tmp/openwrt-manager-traffic.json"
const legacyTrafficStatePath = "/etc/openwrt-manager-traffic.json"
const trafficSaveInterval = 30 * time.Second
const trafficMaxBytes = 300 * 1024

type flowCounters struct {
	OrigBytes  uint64 `json:"orig_bytes"`
	ReplyBytes uint64 `json:"reply_bytes"`
}

type clientTrafficTotals struct {
	RxBytes  uint64 `json:"rx_bytes"` // 客户端接收（下载）
	TxBytes  uint64 `json:"tx_bytes"` // 客户端发送（上传）
	LastSeen int64  `json:"last_seen,omitempty"`
}

type persistentTrafficState struct {
	Version   int                            `json:"version,omitempty"`
	WeekStart int64                          `json:"week_start"`
	UpdatedAt int64                          `json:"updated_at"`
	Clients   map[string]clientTrafficTotals `json:"clients"`
}

var (
	trafficMu        sync.Mutex
	trafficLoaded    bool
	trafficState     = persistentTrafficState{Version: 1, Clients: map[string]clientTrafficTotals{}}
	trafficFlows     = map[string]flowCounters{}
	trafficFlowsInit bool
	trafficLastSave  time.Time
)

func weekStartUnix(t time.Time) int64 {
	wd := int(t.Weekday())
	if wd == 0 {
		wd = 7
	}
	d := t.AddDate(0, 0, -(wd - 1))
	start := time.Date(d.Year(), d.Month(), d.Day(), 0, 0, 0, 0, t.Location())
	return start.Unix()
}

func ensureTrafficWeekLocked(now time.Time) bool {
	ws := weekStartUnix(now)
	if trafficState.Clients == nil {
		trafficState.Clients = map[string]clientTrafficTotals{}
	}
	if trafficState.WeekStart == 0 {
		trafficState.WeekStart = ws
		return false
	}
	if trafficState.WeekStart != ws {
		// 每周一 00:00 刷新；时钟回拨或跨周也重新开始统计。
		trafficState.WeekStart = ws
		trafficState.Clients = map[string]clientTrafficTotals{}
		trafficFlows = map[string]flowCounters{}
		trafficFlowsInit = false
		return true
	}
	return false
}

func loadTrafficStateLocked() {
	if trafficLoaded {
		return
	}
	trafficLoaded = true
	trafficLastSave = time.Now()
	trafficFlows = map[string]flowCounters{}
	trafficFlowsInit = false
	data, err := os.ReadFile(trafficStatePath)
	if err != nil {
		// 迁移到 /tmp 后清理旧的 flash 流量文件，释放空间。
		_ = os.Remove(legacyTrafficStatePath)
		ensureTrafficWeekLocked(time.Now())
		return
	}
	var loaded persistentTrafficState
	if json.Unmarshal(data, &loaded) != nil {
		ensureTrafficWeekLocked(time.Now())
		return
	}
	if loaded.Clients == nil {
		loaded.Clients = map[string]clientTrafficTotals{}
	}
	if loaded.Version == 0 {
		loaded.Version = 1
	}
	trafficState = loaded
	ensureTrafficWeekLocked(time.Now())
}

func pruneTrafficClientsLocked(maxBytes int) []byte {
	if trafficState.Clients == nil {
		trafficState.Clients = map[string]clientTrafficTotals{}
	}
	for {
		data, err := json.Marshal(trafficState)
		if err != nil {
			return nil
		}
		if len(data) <= maxBytes {
			return data
		}
		if len(trafficState.Clients) == 0 {
			// 理论上空 clients 的 JSON 很小；兜底强制重置。
			trafficState = persistentTrafficState{
				Version:   1,
				WeekStart: trafficState.WeekStart,
				UpdatedAt: time.Now().Unix(),
				Clients:   map[string]clientTrafficTotals{},
			}
			data, _ = json.Marshal(trafficState)
			return data
		}
		type item struct {
			mac   string
			seen  int64
			total uint64
		}
		items := make([]item, 0, len(trafficState.Clients))
		for mac, c := range trafficState.Clients {
			items = append(items, item{mac: mac, seen: c.LastSeen, total: c.RxBytes + c.TxBytes})
		}
		// 先淘汰最久未活跃、流量最小的终端；一次至少删 1 条，批量 10% 提升效率。
		sort.Slice(items, func(i, j int) bool {
			if items[i].seen != items[j].seen {
				return items[i].seen < items[j].seen
			}
			if items[i].total != items[j].total {
				return items[i].total < items[j].total
			}
			return items[i].mac < items[j].mac
		})
		remove := len(items) / 10
		if remove < 1 {
			remove = 1
		}
		for i := 0; i < remove && i < len(items); i++ {
			delete(trafficState.Clients, items[i].mac)
		}
	}
}

func saveTrafficStateLocked(force bool) {
	now := time.Now()
	ensureTrafficWeekLocked(now)
	if !force && time.Since(trafficLastSave) < trafficSaveInterval {
		return
	}
	trafficState.Version = 1
	trafficState.UpdatedAt = now.Unix()
	data := pruneTrafficClientsLocked(trafficMaxBytes)
	if data == nil {
		return
	}
	tmp := trafficStatePath + ".tmp"
	if err := os.WriteFile(tmp, data, 0600); err != nil {
		return
	}
	if err := os.Rename(tmp, trafficStatePath); err != nil {
		_ = os.Remove(tmp)
		return
	}
	trafficLastSave = now
}

// saveTrafficStateNow 供进程退出前调用，把累计流量写入 /tmp。
func saveTrafficStateNow() {
	trafficMu.Lock()
	defer trafficMu.Unlock()
	loadTrafficStateLocked()
	saveTrafficStateLocked(true)
}

// trafficStateResponse 返回给 NAS 的流量临时文件状态，用于 NAS 重启后的同步恢复。
func trafficStateResponse() map[string]any {
	trafficMu.Lock()
	defer trafficMu.Unlock()
	loadTrafficStateLocked()
	now := time.Now()
	ensureTrafficWeekLocked(now)
	saveTrafficStateLocked(true)
	data, _ := os.ReadFile(trafficStatePath)
	var state persistentTrafficState
	if json.Unmarshal(data, &state) != nil {
		state = trafficState
	}
	if state.Clients == nil {
		state.Clients = map[string]clientTrafficTotals{}
	}
	return map[string]any{
		"ok":         true,
		"file":       trafficStatePath,
		"file_bytes": len(data),
		"max_bytes":  trafficMaxBytes,
		"week_start": state.WeekStart,
		"updated_at": state.UpdatedAt,
		"now":        now.Unix(),
		"server_tz":  now.Format("-07:00"),
		"clients":    state.Clients,
	}
}

type conntrackFlow struct {
	Key        string
	Proto      string
	OrigSrc    string
	OrigSport  string
	OrigDst    string
	OrigDport  string
	OrigBytes  uint64
	ReplyBytes uint64
}

// parseConntrackLine 解析 /proc/net/nf_conntrack 的一行，提取原始/应答方向字节数。
func parseConntrackLine(line string) (conntrackFlow, bool) {
	var out conntrackFlow
	fields := strings.Fields(line)
	if len(fields) < 10 {
		return out, false
	}
	out.Proto = fields[2]
	if out.Proto != "tcp" && out.Proto != "udp" && out.Proto != "icmp" {
		return out, false
	}
	section := 0
	for _, f := range fields {
		switch {
		case strings.HasPrefix(f, "src="):
			section++
			if section == 1 {
				out.OrigSrc = strings.TrimPrefix(f, "src=")
			}
		case strings.HasPrefix(f, "dst="):
			if section == 1 {
				out.OrigDst = strings.TrimPrefix(f, "dst=")
			}
		case strings.HasPrefix(f, "sport="):
			if section == 1 {
				out.OrigSport = strings.TrimPrefix(f, "sport=")
			}
		case strings.HasPrefix(f, "dport="):
			if section == 1 {
				out.OrigDport = strings.TrimPrefix(f, "dport=")
			}
		case strings.HasPrefix(f, "bytes="):
			v, err := strconv.ParseUint(strings.TrimPrefix(f, "bytes="), 10, 64)
			if err != nil {
				continue
			}
			if section <= 1 {
				out.OrigBytes = v
			} else {
				out.ReplyBytes = v
			}
		}
	}
	if out.OrigSrc == "" || out.OrigDst == "" {
		return out, false
	}
	out.Key = strings.Join([]string{out.Proto, out.OrigSrc, out.OrigSport, out.OrigDst, out.OrigDport}, "|")
	return out, true
}

func ignoredTrafficPeer(ipStr string) bool {
	ip := net.ParseIP(ipStr)
	if ip == nil {
		return true
	}
	if ip.IsMulticast() || ip.IsUnspecified() || ip.IsLoopback() {
		return true
	}
	if ip4 := ip.To4(); ip4 != nil {
		if ip4[3] == 0 || ip4[3] == 255 {
			return true
		}
	}
	return false
}

// updateClientTraffic 根据 conntrack 字节计数增量累计每个终端的上下行流量。
func updateClientTraffic(clients map[string]*ClientInfo, lanIP string) {
	trafficMu.Lock()
	defer trafficMu.Unlock()
	loadTrafficStateLocked()
	now := time.Now()
	ensureTrafficWeekLocked(now)

	ipToMAC := map[string]string{}
	for mac, c := range clients {
		if c == nil || c.IP == "" {
			continue
		}
		if net.ParseIP(c.IP).To4() == nil {
			continue
		}
		ipToMAC[c.IP] = mac
	}

	raw := readFileString("/proc/net/nf_conntrack")
	current := map[string]flowCounters{}
	if raw != "" {
		for _, line := range strings.Split(raw, "\n") {
			line = strings.TrimSpace(line)
			if line == "" {
				continue
			}
			flow, ok := parseConntrackLine(line)
			if !ok {
				continue
			}
			if flow.OrigSrc == lanIP || flow.OrigDst == lanIP {
				continue
			}
			if ignoredTrafficPeer(flow.OrigDst) {
				continue
			}
			macSrc, srcIsClient := ipToMAC[flow.OrigSrc]
			macDst, dstIsClient := ipToMAC[flow.OrigDst]
			if !srcIsClient && !dstIsClient {
				continue
			}

			prev, seen := trafficFlows[flow.Key]
			current[flow.Key] = flowCounters{OrigBytes: flow.OrigBytes, ReplyBytes: flow.ReplyBytes}
			// 进程刚启动/跨周后的第一轮只建立基线，不把已有连接的历史字节重复计入。
			if !trafficFlowsInit {
				continue
			}
			var dOrig, dReply uint64
			if seen && flow.OrigBytes >= prev.OrigBytes {
				dOrig = flow.OrigBytes - prev.OrigBytes
			} else if seen {
				dOrig = flow.OrigBytes
			} else {
				dOrig = flow.OrigBytes
			}
			if seen && flow.ReplyBytes >= prev.ReplyBytes {
				dReply = flow.ReplyBytes - prev.ReplyBytes
			} else if seen {
				dReply = flow.ReplyBytes
			} else {
				dReply = flow.ReplyBytes
			}

			if srcIsClient {
				t := trafficState.Clients[macSrc]
				t.TxBytes += dOrig
				t.RxBytes += dReply
				t.LastSeen = now.Unix()
				trafficState.Clients[macSrc] = t
			}
			if dstIsClient {
				t := trafficState.Clients[macDst]
				t.RxBytes += dOrig
				t.TxBytes += dReply
				t.LastSeen = now.Unix()
				trafficState.Clients[macDst] = t
			}
		}
	}
	trafficFlows = current
	trafficFlowsInit = true

	for mac, c := range clients {
		if c == nil {
			continue
		}
		t, ok := trafficState.Clients[mac]
		if !ok {
			t = clientTrafficTotals{LastSeen: now.Unix()}
			trafficState.Clients[mac] = t
		}
		c.RxBytes = t.RxBytes
		c.TxBytes = t.TxBytes
	}
	saveTrafficStateLocked(false)
}
