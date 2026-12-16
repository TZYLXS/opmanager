package main

import "testing"

func TestParseUCIShowLists(t *testing.T) {
	out := `dhcp.@dnsmasq[0]=dnsmasq
dhcp.@dnsmasq[0].server='223.5.5.5' '119.29.29.29'
network.lan=interface
network.lan.ipaddr='192.168.1.1'
network.lan.ifname='lan1 lan2 lan3'
network.wan=interface
network.wan.proto='dhcp'
`
	cfg := parseUCIShow(out)
	dns := cfg.Secs["@dnsmasq[0]"]
	if dns == nil || dns.Type != "dnsmasq" {
		t.Fatalf("dnsmasq section missing: %+v", cfg.Secs)
	}
	if dns.Opts["server"] != "223.5.5.5 119.29.29.29" {
		t.Fatalf("list value parse mismatch: %q", dns.Opts["server"])
	}
	if cfg.Secs["lan"].Opts["ifname"] != "lan1 lan2 lan3" {
		t.Fatalf("single quoted spaces mismatch: %q", cfg.Secs["lan"].Opts["ifname"])
	}
	if cfg.Secs["wan"].Opts["proto"] != "dhcp" {
		t.Fatalf("wan proto mismatch: %q", cfg.Secs["wan"].Opts["proto"])
	}
}

func TestIPv4SubnetAndPool(t *testing.T) {
	sub, ok := newIPv4Subnet("192.168.1.1", "255.255.255.0")
	if !ok {
		t.Fatal("subnet should parse")
	}
	if uint32ToIPv4(sub.Network) != "192.168.1.0" || uint32ToIPv4(sub.Broadcast) != "192.168.1.255" || sub.Prefix != 24 {
		t.Fatalf("subnet mismatch: %+v", sub)
	}
	if ip, ok := ipFromOffset(sub, 100); !ok || ip != "192.168.1.100" {
		t.Fatalf("start ip mismatch: %s %v", ip, ok)
	}
	if ip, ok := ipFromOffset(sub, 249); !ok || ip != "192.168.1.249" {
		t.Fatalf("end ip mismatch: %s %v", ip, ok)
	}
	if ip, ok := ipFromOffset(sub, 255); !ok || ip != "192.168.1.255" {
		t.Fatalf("broadcast offset mismatch: %s %v", ip, ok)
	}
	if _, ok := ipFromOffset(sub, 256); ok {
		t.Fatal("offset beyond broadcast should fail")
	}
	if _, _, ok := parseIPv4MaskUint("255.0.255.0"); ok {
		t.Fatal("non-contiguous netmask should be rejected")
	}
	if mask, prefix, ok := parseIPv4MaskUint("24"); !ok || prefix != 24 || maskStringFromPrefix(maskPrefix(mask)) != "255.255.255.0" {
		t.Fatalf("prefix mask parse mismatch: %v %d %v", mask, prefix, ok)
	}
	// .100 - .249 => start offset 100, limit 150
	startU, _, _ := parseIPv4Uint("192.168.1.100")
	endU, _, _ := parseIPv4Uint("192.168.1.249")
	startOff := int(startU - sub.Network)
	limit := int(endU-startU) + 1
	if startOff != 100 || limit != 150 || startOff+limit > 255 {
		t.Fatalf("pool calculation mismatch: start=%d limit=%d", startOff, limit)
	}
}

func TestServerListAndLeaseValidation(t *testing.T) {
	raw := parseServerListParam("223.5.5.5, 119.29.29.29；8.8.8.8\n223.5.5.5")
	servers, err := normalizeDNSList(raw)
	if err != nil {
		t.Fatalf("dns list parse failed: %v", err)
	}
	if len(servers) != 3 || servers[0] != "223.5.5.5" || servers[1] != "119.29.29.29" || servers[2] != "8.8.8.8" {
		t.Fatalf("dns servers mismatch: %+v", servers)
	}
	if _, err := normalizeDNSList([]string{"not-an-ip"}); err == nil {
		t.Fatal("invalid dns should be rejected")
	}
	if v, ok := validateLeaseTime("12h"); !ok || v != "12h" {
		t.Fatalf("12h should be valid: %q %v", v, ok)
	}
	if v, ok := validateLeaseTime("infinite"); !ok || v != "infinite" {
		t.Fatalf("infinite should be valid: %q %v", v, ok)
	}
	if _, ok := validateLeaseTime("12hours"); ok {
		t.Fatal("invalid leasetime should be rejected")
	}
}

func TestWANModeHelpers(t *testing.T) {
	cases := map[string]string{
		"PPPoE":     "pppoe",
		"dhcp":      "dhcp",
		"AP":        "ap",
		"Static IP": "static",
		"static_ip": "static",
		"static":    "static",
		"staticip":  "static",
		"USB_WAN":   "usb_wan",
		"usb-wan":   "usb_wan",
	}
	for in, want := range cases {
		if got := normalizeWANMode(in); got != want {
			t.Fatalf("normalizeWANMode(%q)=%q want %q", in, got, want)
		}
	}
	if protoFromWANMode("ap") != "none" || wanModeFromProto("none") != "ap" {
		t.Fatal("ap mode should map to proto none")
	}
	if protoFromWANMode("pppoe") != "pppoe" || protoFromWANMode("dhcp") != "dhcp" || protoFromWANMode("static") != "static" {
		t.Fatal("mode proto mapping mismatch")
	}
}
