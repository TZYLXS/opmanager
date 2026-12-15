package main

import (
	"encoding/json"
	"net"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

const trafficStatePath = "/etc/openwrt-manager-traffic.json"
const trafficSaveInterval = 5 * time.Minute

type flowCounters struct {
	OrigBytes  uint64 `json:"orig_bytes"`
	ReplyBytes uint64 `json:"reply_bytes"`
}

type clientTrafficTotals struct {
	RxBytes uint64 `json:"rx_bytes"` // 客户端接收（下载）
	TxBytes uint64 `json:"tx_bytes"` // 客户端发送（上传）
}

type persistentTrafficState struct {
	Clients map[string]clientTrafficTotals `json:"clients"`
	Flows   map[string]flowCounters        `json:"flows"`
}

var (
	trafficMu       sync.Mutex
	trafficLoaded   bool
	trafficState    = persistentTrafficState{Clients: map[string]clientTrafficTotals{}, Flows: map[string]flowCounters{}}
	trafficLastSave time.Time
)

func loadTrafficStateLocked() {
	if trafficLoaded {
		return
	}
	trafficLoaded = true
	trafficLastSave = time.Now()
	data, err := os.ReadFile(trafficStatePath)
	if err != nil {
		return
	}
	var loaded persistentTrafficState
	if json.Unmarshal(data, &loaded) != nil {
		return
	}
	if loaded.Clients == nil {
		loaded.Clients = map[string]clientTrafficTotals{}
	}
	if loaded.Flows == nil {
		loaded.Flows = map[string]flowCounters{}
	}
	trafficState = loaded
}

func saveTrafficStateLocked(force bool) {
	if !force && time.Since(trafficLastSave) < trafficSaveInterval {
		return
	}
	data, err := json.Marshal(trafficState)
	if err != nil {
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
	trafficLastSave = time.Now()
}

// saveTrafficStateNow 供进程退出前调用，把累计流量落盘。
func saveTrafficStateNow() {
	trafficMu.Lock()
	defer trafficMu.Unlock()
	loadTrafficStateLocked()
	saveTrafficStateLocked(true)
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

			prev, seen := trafficState.Flows[flow.Key]
			var dOrig, dReply uint64
			if seen && flow.OrigBytes >= prev.OrigBytes {
				dOrig = flow.OrigBytes - prev.OrigBytes
			} else {
				dOrig = flow.OrigBytes
			}
			if seen && flow.ReplyBytes >= prev.ReplyBytes {
				dReply = flow.ReplyBytes - prev.ReplyBytes
			} else {
				dReply = flow.ReplyBytes
			}
			current[flow.Key] = flowCounters{OrigBytes: flow.OrigBytes, ReplyBytes: flow.ReplyBytes}

			if srcIsClient {
				t := trafficState.Clients[macSrc]
				t.TxBytes += dOrig
				t.RxBytes += dReply
				trafficState.Clients[macSrc] = t
			}
			if dstIsClient {
				t := trafficState.Clients[macDst]
				t.RxBytes += dOrig
				t.TxBytes += dReply
				trafficState.Clients[macDst] = t
			}
		}
	}
	trafficState.Flows = current

	for mac, c := range clients {
		if c == nil {
			continue
		}
		if t, ok := trafficState.Clients[mac]; ok {
			c.RxBytes = t.RxBytes
			c.TxBytes = t.TxBytes
		}
	}
	saveTrafficStateLocked(false)
}
