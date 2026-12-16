package main

import "testing"

const we826SwconfigShow = `Global attributes:
	enable_vlan: 1
	arl_table: address resolution table
Port 0: MAC 62:b6:0d:79:0f:04
Port 3: MAC 00:00:00:00:e2:5d

Port 0:
	mib: MIB counters
RxGoodByte  : 14477715 (13.8 MiB)
TxByte      : 7624135 (7.2 MiB)

	pvid: 0
	link: port:0 link:up speed:1000baseT full-duplex txflow rxflow 
Port 1:
	mib: No MIB data
	pvid: 1
	link: port:1 link:down
Port 2:
	mib: No MIB data
	pvid: 1
	link: port:2 link:down
Port 3:
	mib: MIB counters
RxGoodByte  : 7551751 (7.2 MiB)
TxByte      : 14407294 (13.7 MiB)

	pvid: 1
	link: port:3 link:up speed:100baseT full-duplex auto
Port 4:
	mib: No MIB data
	pvid: 1
	link: port:4 link:down
VLAN 1:
	vid: 1
	ports: 0t 1 2 3 4 
`

const we826UCI = `network.wan.device='eth1'
network.wan.proto='dhcp'
network.@switch[0]=switch
network.@switch[0].name='switch0'
network.@switch_vlan[0]=switch_vlan
network.@switch_vlan[0].device='switch0'
network.@switch_vlan[0].vlan='1'
network.@switch_vlan[0].ports='1 2 3 4 0t'
`

func TestParseSwconfigWE826Q(t *testing.T) {
	states := parseSwconfigShow(we826SwconfigShow)
	if len(states) != 5 {
		t.Fatalf("expected 5 ports, got %d", len(states))
	}
	if !states[0].Up || states[0].SpeedMbps != 1000 || states[0].Duplex != "full" {
		t.Fatalf("port0 mismatch: %+v", states[0])
	}
	if states[1].Up || states[1].SpeedMbps != 0 {
		t.Fatalf("port1 should be down: %+v", states[1])
	}
	if !states[3].Up || states[3].SpeedMbps != 100 || states[3].RxBytes != 7551751 || states[3].TxBytes != 14407294 {
		t.Fatalf("port3 mismatch: %+v", states[3])
	}
	arl := parseSwconfigARL(we826SwconfigShow)
	if arl[3] != "00:00:00:00:E2:5D" {
		t.Fatalf("arl mismatch: %+v", arl)
	}
	ports := buildSwitchPorts("switch0", states, arl, we826UCI)
	if len(ports) != 4 {
		t.Fatalf("expected 4 physical LAN ports, got %d: %+v", len(ports), ports)
	}
	found := false
	for _, p := range ports {
		if p.Name == "switch0.3" {
			found = true
			if p.Label != "LAN3" || p.Kind != "lan" || p.Link != "up" || p.SpeedMbps == nil || *p.SpeedMbps != 100 || p.MAC != "00:00:00:00:E2:5D" {
				t.Fatalf("switch0.3 mismatch: %+v", p)
			}
		}
	}
	if !found {
		t.Fatalf("missing switch0.3: %+v", ports)
	}
}

func TestSwconfigWANVLAN(t *testing.T) {
	uci := `network.wan.device='eth0.2'
network.@switch_vlan[0]=switch_vlan
network.@switch_vlan[0].device='switch0'
network.@switch_vlan[0].vlan='1'
network.@switch_vlan[0].ports='0t 1 2 3 4'
network.@switch_vlan[1]=switch_vlan
network.@switch_vlan[1].device='switch0'
network.@switch_vlan[1].vlan='2'
network.@switch_vlan[1].ports='0t 5'
`
	meta := buildSwitchPortMeta("switch0", uci, []int{0, 1, 2, 3, 4, 5})
	if meta[5].Kind != "wan" || meta[5].Label != "WAN" {
		t.Fatalf("expected port5 WAN: %+v", meta[5])
	}
	if _, ok := meta[0]; ok {
		t.Fatalf("CPU tagged port 0 should be skipped")
	}
	if meta[4].Label != "LAN4" {
		t.Fatalf("expected port4 LAN4: %+v", meta[4])
	}
}
