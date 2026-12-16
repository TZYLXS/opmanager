package main

import "testing"

func TestExtractInterfaceInfoUsesNexthop(t *testing.T) {
	iface := map[string]any{
		"proto":     "dhcp",
		"l3_device": "eth1",
		"up":        true,
		"ipv4-address": []any{
			map[string]any{"address": "198.51.100.10"},
		},
		"route": []any{
			map[string]any{"target": "0.0.0.0", "mask": 0, "nexthop": "198.51.100.1"},
		},
	}
	ip, _, _, gw, _, up, _ := extractInterfaceInfo(iface)
	if ip != "198.51.100.10" || gw != "198.51.100.1" || !up {
		t.Fatalf("unexpected extract result: ip=%q gw=%q up=%v", ip, gw, up)
	}
}

func TestParseConntrackLine(t *testing.T) {
	line := "ipv4     2 tcp      6 7440 ESTABLISHED src=198.51.100.131 dst=203.0.113.5 sport=51514 dport=443 packets=10 bytes=1200 src=203.0.113.5 dst=198.51.100.110 sport=443 dport=51514 packets=12 bytes=8400 mark=0 zone=0 use=2"
	f, ok := parseConntrackLine(line)
	if !ok {
		t.Fatal("parse failed")
	}
	if f.Proto != "tcp" || f.OrigSrc != "198.51.100.131" || f.OrigDst != "203.0.113.5" || f.OrigBytes != 1200 || f.ReplyBytes != 8400 {
		t.Fatalf("unexpected flow: %+v", f)
	}
	if f.Key != "tcp|198.51.100.131|51514|203.0.113.5|443" {
		t.Fatalf("unexpected key: %q", f.Key)
	}
}
