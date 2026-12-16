package main

import (
	"math"
	"testing"
)

func TestParseCPUUsage(t *testing.T) {
	prev := "cpu  1662 0 5505 57975 289 163 124 0 0 0\ncpu0 863 0 2781 28831 131 113 100 0 0 0\ncpu1 798 0 2723 29144 158 49 24 0 0 0\n"
	cur := "cpu  1700 0 5600 58500 300 170 130 0 0 0\ncpu0 880 0 2820 29050 135 118 105 0 0 0\ncpu1 820 0 2780 29450 165 52 25 0 0 0\n"
	pa, pc := parseCPUTimes(prev)
	ca, cc := parseCPUTimes(cur)
	usage, per := calcCPUUsage(pa, pc, ca, cc)
	if usage <= 0 || usage > 100 {
		t.Fatalf("unexpected cpu usage %.2f", usage)
	}
	if len(per) != 2 {
		t.Fatalf("expected 2 cores, got %d", len(per))
	}
	for _, p := range per {
		if p < 0 || p > 100 {
			t.Fatalf("bad per-core usage %.2f", p)
		}
	}
}

func TestMemory(t *testing.T) {
	sample := "MemTotal:         238752 kB\nMemFree:           25476 kB\nMemAvailable:      35564 kB\nBuffers:              20 kB\nCached:            46856 kB\nSwapTotal:             0 kB\nSwapFree:              0 kB\n"
	m := buildMemoryInfo(parseMeminfo(sample))
	if m.Total != 238752*1024 {
		t.Fatalf("total mismatch: %d", m.Total)
	}
	if m.Available != 35564*1024 {
		t.Fatalf("available mismatch: %d", m.Available)
	}
	if m.Used != (238752-35564)*1024 {
		t.Fatalf("used mismatch: %d", m.Used)
	}
	if math.Abs(m.UsagePct-85.1) > 0.1 {
		t.Fatalf("usage pct mismatch: %.2f", m.UsagePct)
	}
}

func TestParseProcNetDev(t *testing.T) {
	sample := `Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
  eth0:  186737    1636    0    0    0     0          0         0  1010732    2226    0    0    0     0       0          0
  lan2:  180193    1636    0    4    0     0          0         0   978319    2045    0    0    0     0       0          0
    lo:   41462     466    0    0    0     0          0         0    41462     466    0    0    0     0       0          0
`
	c := parseProcNetDev(sample)
	if c["eth0"].RxBytes != 186737 || c["eth0"].TxBytes != 1010732 {
		t.Fatalf("eth0 mismatch: %+v", c["eth0"])
	}
	if c["lan2"].RxDrop != 4 || c["lan2"].TxPackets != 2045 {
		t.Fatalf("lan2 mismatch: %+v", c["lan2"])
	}
	if got := calcRateBps(1000, 2000, 2.0); got != 4000 {
		t.Fatalf("rate mismatch: %d", got)
	}
}

func TestDHCPLeasesAndARP(t *testing.T) {
	leases := "1796000000 aa:bb:cc:dd:ee:01 192.168.1.100 DEMO-CLIENT 01:aa:bb:cc:dd:ee:01\n0 aa:bb:cc:dd:ee:ff 192.168.1.20 * *\n"
	ls := parseDHCPLeases(leases)
	if len(ls) != 2 || ls[0].MAC != "AA:BB:CC:DD:EE:01" || ls[0].Hostname != "DEMO-CLIENT" {
		t.Fatalf("lease parse mismatch: %+v", ls)
	}
	if ls[1].Hostname != "" {
		t.Fatalf("wildcard hostname should be empty: %+v", ls[1])
	}
	arp := "IP address       HW type     Flags       HW address            Mask     Device\n192.168.1.100    0x1         0x2         aa:bb:cc:dd:ee:01     *        br-lan\n192.168.1.9      0x1         0x0         00:00:00:00:00:00     *        br-lan\n"
	as := parseARP(arp)
	if len(as) != 1 || as[0].MAC != "AA:BB:CC:DD:EE:01" || !as[0].Complete || as[0].Device != "br-lan" {
		t.Fatalf("arp parse mismatch: %+v", as)
	}
}

func TestIwinfo(t *testing.T) {
	info := `wlan0    ESSID: "Test-WiFi-2.4G"
          Access Point: AA:BB:CC:DD:EE:02
          Mode: Master  Channel: 6 (2.437 GHz)  HT Mode: HE40
          Tx-Power: 24 dBm
          Bit Rate: 573.0 MBit/s
          Encryption: WPA2 PSK (CCMP)
`
	d := parseIwinfoInfo(info)
	if d.ESSID != "Test-WiFi-2.4G" || d.Channel != "6" || d.Width != "HE40" {
		t.Fatalf("iwinfo mismatch: %+v", d)
	}
	if d.TxPowerDbm == nil || *d.TxPowerDbm != 24 {
		t.Fatalf("txpower mismatch: %+v", d.TxPowerDbm)
	}
	if d.BitrateMbps == nil || *d.BitrateMbps != 573.0 {
		t.Fatalf("bitrate mismatch: %+v", d.BitrateMbps)
	}
	if d.Encryption != "WPA2 PSK (CCMP)" {
		t.Fatalf("encryption mismatch: %q", d.Encryption)
	}
}

func TestAssocList(t *testing.T) {
	sample := `AA:BB:CC:DD:EE:01  -52 dBm / -95 dBm (SNR 43)  1200 ms ago
	RX: 433.0 MBit/s, MCS 9, 20MHz                123 Pkts.
	TX: 866.7 MBit/s, MCS 9, 40MHz                456 Pkts.
AA:BB:CC:DD:EE:02  -67 dBm / -95 dBm (SNR 28)  300 ms ago
	RX: 72.2 MBit/s, MCS 7, 20MHz                10 Pkts.
	TX: 144.4 MBit/s, MCS 7, 20MHz               20 Pkts.
`
	sts := parseAssocList(sample)
	if len(sts) != 2 {
		t.Fatalf("expected 2 stations, got %d", len(sts))
	}
	if sts[0].MAC != "AA:BB:CC:DD:EE:01" || *sts[0].RSSIDbm != -52 || sts[0].RxRateMbps != 433.0 || sts[0].TxRateMbps != 866.7 {
		t.Fatalf("station0 mismatch: %+v", sts[0])
	}
	if sts[1].RxRateMbps != 72.2 || sts[1].TxRateMbps != 144.4 {
		t.Fatalf("station1 mismatch: %+v", sts[1])
	}
}

func TestHNATStats(t *testing.T) {
	sample := "PPE_NUM=2\nALL_PPE0=16384\nBIND_PPE0=123\nALL_PPE1=16384\nBIND_PPE1=45\n"
	n, ppe := parseHNATStats(sample)
	if n != 2 || len(ppe) != 2 {
		t.Fatalf("ppe parse mismatch: n=%d ppe=%+v", n, ppe)
	}
	if ppe[0].ID != 0 || ppe[0].Total != 16384 || ppe[0].Bound != 123 {
		t.Fatalf("ppe0 mismatch: %+v", ppe[0])
	}
	if math.Abs(ppe[0].UsagePct-0.75) > 0.02 {
		t.Fatalf("ppe0 pct mismatch: %.4f", ppe[0].UsagePct)
	}
	if ppe[1].Bound != 45 || math.Abs(ppe[1].UsagePct-0.27) > 0.02 {
		t.Fatalf("ppe1 mismatch: %+v", ppe[1])
	}
	// 典型 PPE 输出
	n2, ppe2 := parseHNATStats("PPE_NUM=2\nALL_PPE0=16384\nBIND_PPE0=0\nALL_PPE1=16384\nBIND_PPE1=0\n")
	if n2 != 2 || len(ppe2) != 2 || ppe2[0].UsagePct != 0 || ppe2[1].UsagePct != 0 {
		t.Fatalf("zero ppe mismatch: %d %+v", n2, ppe2)
	}
}

func TestParseWifiStatus(t *testing.T) {
	sample := `{"ra":{"up":true,"disabled":false,"config":{"band":"2g","channel":"6","htmode":"HE40"},"interfaces":[{"section":"default_radio0","ifname":"ra0","config":{"ssid":"Test-WiFi-2.4G","encryption":"psk2","mode":"ap"},"stations":[{"mac":"aa:bb:cc:dd:ee:01","signal":-58}]}]},"rax":{"up":true,"disabled":false,"config":{"band":"5g","channel":"36"},"interfaces":[{"section":"default_radio1","ifname":"rax0","config":{"ssid":"Test-WiFi-5G","encryption":"sae-mixed","mode":"ap"},"stations":[]}]}}`
	radios, err := parseWifiStatus([]byte(sample))
	if err != nil {
		t.Fatalf("parse wifi status: %v", err)
	}
	if len(radios) != 2 || radios["ra"].Config.Band != "2g" || radios["ra"].Interfaces[0].Ifname != "ra0" {
		t.Fatalf("wifi status mismatch: %+v", radios)
	}
	if len(radios["ra"].Interfaces[0].Stations) != 1 {
		t.Fatalf("stations mismatch")
	}
}

func TestParseUCIShowAndBands(t *testing.T) {
	out := `wireless.ra=wifi-device
wireless.ra.band='2g'
wireless.ra.channel='1'
wireless.ra0=wifi-iface
wireless.ra0.device='ra'
wireless.ra0.mode='ap'
wireless.ra0.ssid='Test-WiFi-2.4G'
wireless.rax=wifi-device
wireless.rax.band='5g'
wireless.ra0.key='secretsecret'
`
	cfg := parseUCIShow(out)
	if len(cfg.Order) != 3 || cfg.Secs["ra"].Type != "wifi-device" || cfg.Secs["ra"].Opts["band"] != "2g" {
		t.Fatalf("uci show parse mismatch: %+v", cfg)
	}
	if cfg.Secs["ra0"].Opts["ssid"] != "Test-WiFi-2.4G" || cfg.Secs["ra0"].Opts["key"] != "secretsecret" {
		t.Fatalf("uci option mismatch: %+v", cfg.Secs["ra0"])
	}
	if bandFromRadio(cfg.Secs["ra"]) != "2g" || bandFromRadio(cfg.Secs["rax"]) != "5g" {
		t.Fatalf("bandFromRadio mismatch")
	}
	if normalizeBandToken("2.4G") != "2g" || normalizeBandToken("5G") != "5g" || formatBand("2g") != "2.4G" {
		t.Fatalf("band normalization mismatch")
	}
}

func TestDeviceFingerprint(t *testing.T) {
	compat := "qihoo,360t7\x00mediatek,mt7981"
	if got := formatSoCFromCompatible(compat); got != "MediaTek MT7981" {
		t.Fatalf("soc mismatch: %q", got)
	}
	cpuinfo := "processor\t: 0\nCPU part\t: 0xd03\nprocessor\t: 1\nCPU part\t: 0xd03\n"
	if got := parseCPUModel(cpuinfo); got != "ARMv8 Cortex-A53" {
		t.Fatalf("cpu model mismatch: %q", got)
	}
	if n := countCPUCores(cpuinfo); n != 2 {
		t.Fatalf("core count mismatch: %d", n)
	}
	mipsCpuinfo := "system type\t\t: Qualcomm Atheros QCA9533 ver 2 rev 0\nmachine\t\t\t: ZBT WE826-Q\nprocessor\t\t: 0\ncpu model\t\t: MIPS 24Kc V7.4\n"
	if got := parseCPUModel(mipsCpuinfo); got != "MIPS 24Kc V7.4" {
		t.Fatalf("mips cpu model mismatch: %q", got)
	}
	if n := countCPUCores(mipsCpuinfo); n != 1 {
		t.Fatalf("mips core count mismatch: %d", n)
	}
}

func TestConfigParser(t *testing.T) {
	data := "config manager 'main'\n\toption enabled '1'\n\toption listen '0.0.0.0:8898'\n\toption token 'abc123'\n\toption allow_write '0'\n\toption log_limit '50'\n"
	secs := parseUCI(data)
	m := secs["main"]
	if m["token"] != "abc123" || m["allow_write"] != "0" || !parseUCITrue(m["enabled"]) {
		t.Fatalf("uci config parse mismatch: %+v", m)
	}
}

func TestSockStatAndInterfaceDump(t *testing.T) {
	s := parseSockStat("sockets: used 142\nTCP: inuse 12 orphan 0 tw 3 alloc 20 mem 2\nUDP: inuse 5 mem 1\n")
	if s.TCPInUse != 12 || s.TCPTimeWait != 3 || s.UDPInUse != 5 {
		t.Fatalf("sockstat mismatch: %+v", s)
	}
	dump := `{"interface":[{"interface":"lan","up":true,"proto":"static","l3_device":"br-lan","ipv4-address":[{"address":"192.168.1.1","mask":24}],"route":[],"dns-server":["192.168.1.1"],"uptime":100},{"interface":"wan","up":false,"proto":"dhcp","l3_device":"wan","ipv4-address":[],"route":[],"dns-server":[],"uptime":0}]}`
	res, err := parseInterfaceDump([]byte(dump))
	if err != nil {
		t.Fatalf("dump parse: %v", err)
	}
	lan, _ := res["lan"].(map[string]any)
	ip, _, _, _, _, up, _ := extractInterfaceInfo(lan)
	if ip != "192.168.1.1" || !up {
		t.Fatalf("lan extract mismatch: ip=%s up=%v", ip, up)
	}
	wan, _ := res["wan"].(map[string]any)
	_, _, _, _, _, upW, _ := extractInterfaceInfo(wan)
	if upW {
		t.Fatalf("wan should be down")
	}
}
