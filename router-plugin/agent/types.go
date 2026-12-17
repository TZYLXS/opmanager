package main

type AgentInfo struct {
	Version           string   `json:"version"`
	Listen            string   `json:"listen"`
	AllowWrite        bool     `json:"allow_write"`
	UptimeSec         int64    `json:"uptime_sec"`
	FirewallAuto      bool     `json:"firewall_auto"`
	FirewallWhitelist []string `json:"firewall_whitelist"`
}

type DeviceInfo struct {
	Hostname  string `json:"hostname"`
	Model     string `json:"model"`
	Board     string `json:"board"`
	SoC       string `json:"soc"`
	CPUModel  string `json:"cpu_model"`
	CPUCores  int    `json:"cpu_cores"`
	Firmware  string `json:"firmware"`
	Distro    string `json:"distro"`
	Revision  string `json:"revision"`
	Kernel    string `json:"kernel"`
	Arch      string `json:"arch"`
	UptimeSec int64  `json:"uptime_sec"`
	LANIP     string `json:"lan_ip"`
	MAC       string `json:"mac"`
}

type MemoryInfo struct {
	Total     int64   `json:"total"`
	Used      int64   `json:"used"`
	Available int64   `json:"available"`
	Free      int64   `json:"free"`
	Buffers   int64   `json:"buffers"`
	Cached    int64   `json:"cached"`
	SwapTotal int64   `json:"swap_total"`
	SwapFree  int64   `json:"swap_free"`
	UsagePct  float64 `json:"usage_pct"`
}

type StorageInfo struct {
	Mount     string  `json:"mount"`
	Total     int64   `json:"total"`
	Used      int64   `json:"used"`
	Available int64   `json:"available"`
	UsagePct  float64 `json:"usage_pct"`
}

type ConntrackInfo struct {
	Count    int     `json:"count"`
	Max      int     `json:"max"`
	UsagePct float64 `json:"usage_pct"`
}

type SockStatInfo struct {
	TCPInUse    int `json:"tcp_inuse"`
	TCPTimeWait int `json:"tcp_tw"`
	UDPInUse    int `json:"udp_inuse"`
}

type SystemInfo struct {
	Load          []float64     `json:"load"`
	CPUUsagePct   float64       `json:"cpu_usage_pct"`
	CPUPerCorePct []float64     `json:"cpu_per_core_pct"`
	Memory        MemoryInfo    `json:"memory"`
	Storage       StorageInfo   `json:"storage"`
	Conntrack     ConntrackInfo `json:"conntrack"`
	SockStat      SockStatInfo  `json:"sockstat"`
}

type WANInfo struct {
	Interface string   `json:"interface"`
	Status    string   `json:"status"`
	Internet  bool     `json:"internet"`
	Proto     string   `json:"proto"`
	IP        string   `json:"ip"`
	Gateway   string   `json:"gateway"`
	DNS       []string `json:"dns"`
	Device    string   `json:"device"`
	UptimeSec int      `json:"uptime_sec"`
	Note      string   `json:"note,omitempty"`
}

type PPEInfo struct {
	ID       int     `json:"id"`
	Total    int     `json:"total"`
	Bound    int     `json:"bound"`
	UsagePct float64 `json:"usage_pct"`
}

type HNATInfo struct {
	Supported bool      `json:"supported"`
	Enabled   bool      `json:"enabled"`
	PPECount  int       `json:"ppe_count"`
	PPE       []PPEInfo `json:"ppe"`
	Note      string    `json:"note,omitempty"`
}

type PortInfo struct {
	Name             string `json:"name"`
	Label            string `json:"label"`
	Kind             string `json:"kind"`
	Link             string `json:"link"`
	Carrier          bool   `json:"carrier"`
	SpeedMbps        *int   `json:"speed_mbps"`
	Duplex           string `json:"duplex"`
	MAC              string `json:"mac"`
	IPv4             string `json:"ipv4"`
	RxBytes          uint64 `json:"rx_bytes"`
	TxBytes          uint64 `json:"tx_bytes"`
	RxPackets        uint64 `json:"rx_packets"`
	TxPackets        uint64 `json:"tx_packets"`
	RxErrs           uint64 `json:"rx_errs"`
	TxErrs           uint64 `json:"tx_errs"`
	RxRateBps        uint64 `json:"rx_rate_bps"`
	TxRateBps        uint64 `json:"tx_rate_bps"`
	WirelessRateMbps *int   `json:"wireless_rate_mbps,omitempty"`
	SSID             string `json:"ssid,omitempty"`
}

type WifiInfo struct {
	Band        string   `json:"band"`
	Device      string   `json:"device"`
	Ifname      string   `json:"ifname"`
	SSID        string   `json:"ssid"`
	Enabled     bool     `json:"enabled"`
	Channel     string   `json:"channel"`
	Width       string   `json:"width"`
	Security    string   `json:"security"`
	Clients     int      `json:"clients"`
	TxPowerDbm  *int     `json:"txpower_dbm,omitempty"`
	BitrateMbps *float64 `json:"bitrate_mbps,omitempty"`
	Mode        string   `json:"mode,omitempty"`
}

type ClientInfo struct {
	Name       string  `json:"name"`
	MAC        string  `json:"mac"`
	IP         string  `json:"ip"`
	Connection string  `json:"connection"`
	RSSIDbm    *int    `json:"rssi_dbm"`
	TxRateMbps float64 `json:"tx_rate_mbps"`
	RxRateMbps float64 `json:"rx_rate_mbps"`
	Online     bool    `json:"online"`
	Wired      bool    `json:"wired"`
	Ifname     string  `json:"ifname,omitempty"`
	RxBytes    uint64  `json:"rx_bytes"`
	TxBytes    uint64  `json:"tx_bytes"`
	Bound      bool    `json:"bound"`
}

type ControllerInfo struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	Model     string `json:"model"`
	IP        string `json:"ip"`
	Status    string `json:"status"`
	Backhaul  string `json:"backhaul"`
	Clients   int    `json:"clients"`
	UptimeSec int64  `json:"uptime_sec"`
}

type MeshInfo struct {
	Supported  bool             `json:"supported"`
	Standard   string           `json:"standard"`
	Controller ControllerInfo   `json:"controller"`
	Agents     []map[string]any `json:"agents"`
}

type Snapshot struct {
	OK          bool             `json:"ok"`
	CollectedAt string           `json:"collected_at"`
	Agent       AgentInfo        `json:"agent"`
	Device      DeviceInfo       `json:"device"`
	System      SystemInfo       `json:"system"`
	WAN         WANInfo          `json:"wan"`
	USBWAN      USBWANConfigInfo `json:"usb_wan"`
	Features    NetFeatureInfo   `json:"features"`
	HNAT        HNATInfo         `json:"hnat"`
	Ports       []PortInfo       `json:"ports"`
	Wifi        []WifiInfo       `json:"wifi"`
	Clients     []ClientInfo     `json:"clients"`
	Mesh        MeshInfo         `json:"mesh"`
}

type ActionRequest struct {
	Action  string         `json:"action"`
	Params  map[string]any `json:"params"`
	Confirm bool           `json:"confirm"`
	DryRun  bool           `json:"dry_run"`
}
