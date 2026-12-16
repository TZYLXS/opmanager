package main

import (
	"fmt"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

type swPortState struct {
	Port      int
	Up        bool
	SpeedMbps int
	Duplex    string
	RxBytes   uint64
	TxBytes   uint64
}

type swVLAN struct {
	Index  int
	Device string
	VLAN   string
	Ports  string
}

type swPortMeta struct {
	Name   string
	Label  string
	Kind   string
	Tagged bool
}

var (
	swPortBlockRe = regexp.MustCompile(`^Port (\d+):$`)
	swARLRe       = regexp.MustCompile(`^Port (\d+):\s+MAC\s+([0-9A-Fa-f:]{17})`)
	swVLANRe      = regexp.MustCompile(`^network\.@switch_vlan\[(\d+)\]\.([A-Za-z0-9_]+)=(.*)$`)
)

func parseSwconfigNames(out string) []string {
	names := make([]string, 0)
	for _, raw := range strings.Split(out, "\n") {
		line := strings.TrimSpace(raw)
		if !strings.HasPrefix(line, "Found:") {
			continue
		}
		fields := strings.Fields(strings.TrimPrefix(line, "Found:"))
		if len(fields) > 0 {
			names = append(names, fields[0])
		}
	}
	return names
}

func parseAfterColonUint(line string) uint64 {
	idx := strings.Index(line, ":")
	if idx < 0 {
		return 0
	}
	fields := strings.Fields(line[idx+1:])
	if len(fields) == 0 {
		return 0
	}
	v, _ := strconv.ParseUint(fields[0], 10, 64)
	return v
}

func parseSwconfigShow(out string) map[int]*swPortState {
	states := map[int]*swPortState{}
	var cur *swPortState
	for _, raw := range strings.Split(out, "\n") {
		line := strings.TrimSpace(raw)
		if m := swPortBlockRe.FindStringSubmatch(line); m != nil {
			n, _ := strconv.Atoi(m[1])
			cur = states[n]
			if cur == nil {
				cur = &swPortState{Port: n}
				states[n] = cur
			}
			continue
		}
		if cur == nil {
			continue
		}
		switch {
		case strings.HasPrefix(line, "link:"):
			for _, tok := range strings.Fields(line) {
				switch {
				case tok == "link:up":
					cur.Up = true
				case tok == "link:down":
					cur.Up = false
				case strings.HasPrefix(tok, "speed:"):
					s := strings.TrimPrefix(tok, "speed:")
					s = strings.TrimSuffix(s, "baseT")
					if v, err := strconv.Atoi(s); err == nil {
						cur.SpeedMbps = v
					}
				case tok == "full-duplex":
					cur.Duplex = "full"
				case tok == "half-duplex":
					cur.Duplex = "half"
				}
			}
		case strings.HasPrefix(line, "RxGoodByte"):
			cur.RxBytes = parseAfterColonUint(line)
		case strings.HasPrefix(line, "TxByte"):
			cur.TxBytes = parseAfterColonUint(line)
		}
	}
	return states
}

func parseSwconfigARL(out string) map[int]string {
	res := map[int]string{}
	for _, raw := range strings.Split(out, "\n") {
		line := strings.TrimSpace(raw)
		m := swARLRe.FindStringSubmatch(line)
		if m == nil {
			continue
		}
		n, _ := strconv.Atoi(m[1])
		mac := normalizeMAC(m[2])
		if mac == "" || mac == "00:00:00:00:00:00" {
			continue
		}
		if _, exists := res[n]; !exists {
			res[n] = mac
		}
	}
	return res
}

func unquoteUCI(v string) string {
	v = strings.TrimSpace(v)
	v = strings.Trim(v, "'\"")
	return v
}

func parseSwitchVLANs(out string) ([]swVLAN, string) {
	sections := map[int]map[string]string{}
	wanDevice := ""
	for _, raw := range strings.Split(out, "\n") {
		line := strings.TrimSpace(raw)
		if strings.HasPrefix(line, "network.wan.device=") {
			wanDevice = unquoteUCI(strings.TrimPrefix(line, "network.wan.device="))
			continue
		}
		if wanDevice == "" && strings.HasPrefix(line, "network.wan.ifname=") {
			wanDevice = unquoteUCI(strings.TrimPrefix(line, "network.wan.ifname="))
			continue
		}
		m := swVLANRe.FindStringSubmatch(line)
		if m == nil {
			continue
		}
		idx, _ := strconv.Atoi(m[1])
		sec := sections[idx]
		if sec == nil {
			sec = map[string]string{}
			sections[idx] = sec
		}
		sec[m[2]] = unquoteUCI(m[3])
	}
	idxs := make([]int, 0, len(sections))
	for idx := range sections {
		idxs = append(idxs, idx)
	}
	sort.Ints(idxs)
	vlans := make([]swVLAN, 0, len(idxs))
	for _, idx := range idxs {
		sec := sections[idx]
		vlans = append(vlans, swVLAN{
			Index:  idx,
			Device: sec["device"],
			VLAN:   sec["vlan"],
			Ports:  sec["ports"],
		})
	}
	return vlans, wanDevice
}

// buildSwitchPortMeta 将 swconfig 物理端口映射为 LAN1..LANn / WAN 展示信息。
// 交换机 VLAN 中带 t/* 后缀的是 CPU trunk 口，不作为物理网口展示。
func buildSwitchPortMeta(devName, uciOut string, portIDs []int) map[int]swPortMeta {
	vlans, wanDevice := parseSwitchVLANs(uciOut)
	tagged := map[int]bool{}
	portVLAN := map[int]string{}
	for _, v := range vlans {
		if v.Device != "" && v.Device != devName {
			continue
		}
		for _, tok := range strings.Fields(v.Ports) {
			if tok == "" {
				continue
			}
			isTagged := strings.HasSuffix(tok, "t") || strings.HasSuffix(tok, "*")
			numStr := strings.TrimRight(tok, "t*")
			p, err := strconv.Atoi(numStr)
			if err != nil {
				continue
			}
			if isTagged {
				tagged[p] = true
			} else {
				portVLAN[p] = v.VLAN
			}
		}
	}
	if len(vlans) == 0 {
		tagged[0] = true
	}
	wanVLAN := ""
	if idx := strings.LastIndex(wanDevice, "."); idx > 0 {
		wanVLAN = wanDevice[idx+1:]
	}

	sortedIDs := append([]int(nil), portIDs...)
	sort.Ints(sortedIDs)
	meta := map[int]swPortMeta{}
	lanNo := 0
	for _, p := range sortedIDs {
		if tagged[p] {
			continue
		}
		kind := "lan"
		label := ""
		if wanVLAN != "" && portVLAN[p] == wanVLAN {
			kind = "wan"
			label = "WAN"
		} else {
			lanNo++
			label = fmt.Sprintf("LAN%d", lanNo)
		}
		meta[p] = swPortMeta{
			Name:   fmt.Sprintf("%s.%d", devName, p),
			Label:  label,
			Kind:   kind,
			Tagged: false,
		}
	}
	return meta
}

func buildSwitchPorts(devName string, states map[int]*swPortState, arl map[int]string, uciOut string) []PortInfo {
	ids := make([]int, 0, len(states))
	for id := range states {
		ids = append(ids, id)
	}
	sort.Ints(ids)
	meta := buildSwitchPortMeta(devName, uciOut, ids)
	ports := make([]PortInfo, 0, len(meta))
	for _, id := range ids {
		m, ok := meta[id]
		if !ok {
			continue
		}
		st := states[id]
		link := "down"
		if st.Up {
			link = "up"
		}
		var speedPtr *int
		if st.SpeedMbps > 0 {
			v := st.SpeedMbps
			speedPtr = &v
		}
		ports = append(ports, PortInfo{
			Name:      m.Name,
			Label:     m.Label,
			Kind:      m.Kind,
			Link:      link,
			Carrier:   st.Up,
			SpeedMbps: speedPtr,
			Duplex:    st.Duplex,
			MAC:       arl[id],
			RxBytes:   st.RxBytes,
			TxBytes:   st.TxBytes,
		})
	}
	return ports
}

func switchSnapshots() ([]string, map[string]map[int]*swPortState, map[string]map[int]string, string) {
	namesOut, _, err := runCommand(1500*time.Millisecond, "swconfig", "list")
	if err != nil {
		return nil, nil, nil, ""
	}
	names := parseSwconfigNames(namesOut)
	if len(names) == 0 {
		return nil, nil, nil, ""
	}
	uciOut, _, _ := runCommand(1500*time.Millisecond, "uci", "show", "network")
	states := map[string]map[int]*swPortState{}
	arls := map[string]map[int]string{}
	valid := make([]string, 0, len(names))
	for _, dev := range names {
		show, _, err := runCommand(1500*time.Millisecond, "swconfig", "dev", dev, "show")
		if err != nil || strings.TrimSpace(show) == "" {
			continue
		}
		st := parseSwconfigShow(show)
		if len(st) == 0 {
			continue
		}
		states[dev] = st
		arls[dev] = parseSwconfigARL(show)
		valid = append(valid, dev)
	}
	return valid, states, arls, uciOut
}

// collectSwitchPorts 针对 swconfig 架构（如 QCA9533 / ImmortalWrt 21.02）补采物理交换机端口。
func collectSwitchPorts(existing []PortInfo) []PortInfo {
	for _, p := range existing {
		// 只有设备本身已暴露 lan* 物理接口（DSA 等）时才跳过 swconfig；
		// 单独存在的 WAN 口（如 eth1）不能阻止交换机 LAN 口采集。
		if p.Kind == "lan" {
			return nil
		}
	}
	devs, states, arls, uciOut := switchSnapshots()
	out := make([]PortInfo, 0)
	for _, dev := range devs {
		out = append(out, buildSwitchPorts(dev, states[dev], arls[dev], uciOut)...)
	}
	return out
}

// collectSwitchWiredMap 返回交换机 ARL 表里 MAC -> LANx 及对应协商速率。
func collectSwitchWiredMap() (map[string]string, map[string]int) {
	devs, states, arls, uciOut := switchSnapshots()
	macToPort := map[string]string{}
	portSpeed := map[string]int{}
	for _, dev := range devs {
		ids := make([]int, 0, len(states[dev]))
		for id := range states[dev] {
			ids = append(ids, id)
		}
		meta := buildSwitchPortMeta(dev, uciOut, ids)
		for id, m := range meta {
			mac := arls[dev][id]
			if mac == "" {
				continue
			}
			macToPort[mac] = m.Label
			if st := states[dev][id]; st != nil && st.SpeedMbps > 0 {
				portSpeed[m.Label] = st.SpeedMbps
			}
		}
	}
	return macToPort, portSpeed
}
