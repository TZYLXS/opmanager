package main

import (
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestParseBridgeMACS(t *testing.T) {
	data := "port no mac addr                is local?       ageing timer\n" +
		"  1      aa:bb:cc:dd:ee:01       no                 1.23\n" +
		"  1      aa:bb:cc:dd:ee:02       yes                0.00\n" +
		"  3      aa:bb:cc:dd:ee:03       no                 0.50\n" +
		"garbage line\n"
	got := parseBridgeMACs(data)
	if len(got) != 2 {
		t.Fatalf("expected 2 remote bridge macs, got %d: %v", len(got), got)
	}
	if got["AA:BB:CC:DD:EE:01"] != 1 || got["AA:BB:CC:DD:EE:03"] != 3 {
		t.Fatalf("unexpected bridge mac mapping: %v", got)
	}
	if _, ok := got["AA:BB:CC:DD:EE:02"]; ok {
		t.Fatal("local bridge entry must be ignored")
	}
	if !isWiredBridgePort("lan2") || !isWiredBridgePort("eth0") || isWiredBridgePort("ra0") {
		t.Fatal("unexpected wired bridge port classification")
	}
}

func TestBridgeCandidateIPs24(t *testing.T) {
	_, ipnet, err := net.ParseCIDR("192.168.1.10/24")
	if err != nil {
		t.Fatal(err)
	}
	self := net.ParseIP("192.168.1.10")
	got := bridgeCandidateIPs(self, ipnet, []string{"10.0.0.5", "192.168.1.10", "192.168.1.20"})
	if len(got) != 254 {
		t.Fatalf("expected 254 subnet hosts minus self plus 1 extra = 254, got %d", len(got))
	}
	seen := map[string]bool{}
	for _, ip := range got {
		if seen[ip] {
			t.Fatalf("duplicate candidate %s", ip)
		}
		seen[ip] = true
	}
	if seen["192.168.1.10"] {
		t.Fatal("self IP must be excluded")
	}
	if seen["192.168.1.1"] != true || seen["192.168.1.254"] != true {
		t.Fatalf("expected full /24 host range, got first/last missing")
	}
	if !seen["10.0.0.5"] || !seen["192.168.1.20"] {
		t.Fatalf("expected ARP extras included: %v", got)
	}
}

func TestBridgeCandidateIPs25(t *testing.T) {
	_, ipnet, err := net.ParseCIDR("192.168.5.66/25")
	if err != nil {
		t.Fatal(err)
	}
	self := net.ParseIP("192.168.5.66")
	got := bridgeCandidateIPs(self, ipnet, nil)
	if len(got) != 125 {
		t.Fatalf("expected /25 usable hosts minus self = 125, got %d", len(got))
	}
	for _, ip := range got {
		if ip == "192.168.5.128" || ip == "192.168.5.0" || ip == "192.168.5.66" {
			t.Fatalf("unexpected candidate %s", ip)
		}
	}
}

func TestProbeBridgePeer(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/bridge/identity" {
			http.NotFound(w, r)
			return
		}
		if r.Header.Get("X-Agent-Token") != "shared-token" {
			w.WriteHeader(http.StatusUnauthorized)
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": false})
			return
		}
		_ = json.NewEncoder(w).Encode(BridgeIdentityResponse{
			OK:      true,
			Service: "openwrt-manager-agent",
			Version: "1.3.0",
			Identity: BridgeNode{
				ID: "AABBCCDDEEFF", Name: "wrt-2", Hostname: "wrt-2",
				Model: "QWRT", LANIP: "192.168.1.2", LANMAC: "AA:BB:CC:DD:EE:FF",
				LANCIDR: "192.168.1.0/24",
			},
		})
	}))
	defer srv.Close()

	client := srv.Client()
	node, reachable, authorized := probeBridgePeer(client, srv.URL, "shared-token")
	if !reachable || !authorized || node.ID != "AABBCCDDEEFF" || node.BaseURL != srv.URL {
		t.Fatalf("unexpected authorized result: node=%+v reachable=%v authorized=%v", node, reachable, authorized)
	}
	_, reachable, authorized = probeBridgePeer(client, srv.URL, "wrong-token")
	if !reachable || authorized {
		t.Fatalf("wrong token must not authorize: reachable=%v authorized=%v", reachable, authorized)
	}
}
