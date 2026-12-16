package main

import "testing"

func TestFindUSBWANSection(t *testing.T) {
	cfg := parseUCIShow(`network.loopback=interface
network.loopback.device='lo'
network.wan=interface
network.wan.device='eth1'
network.wan.proto='dhcp'
network.USB_WAN=interface
network.USB_WAN.proto='dhcp'
network.USB_WAN.device='usb0'
`)
	name, sec := findUSBWANSection(cfg)
	if name != "USB_WAN" || sec == nil {
		t.Fatalf("USB_WAN section not found: %q %+v", name, sec)
	}
	if sec.Opts["device"] != "usb0" || sec.Opts["proto"] != "dhcp" {
		t.Fatalf("USB_WAN opts mismatch: %+v", sec.Opts)
	}
}

func TestFindUSBWANSectionFallbackByDevice(t *testing.T) {
	cfg := parseUCIShow(`network.modem=interface
network.modem.proto='dhcp'
network.modem.device='usb1'
`)
	name, sec := findUSBWANSection(cfg)
	if name != "modem" || sec == nil {
		t.Fatalf("USB bridge section by device not found: %q %+v", name, sec)
	}
}

func TestDeriveNetFeaturesWE826(t *testing.T) {
	fw := parseUCIShow(`firewall.@defaults[0]=defaults
firewall.@defaults[0].flow_offloading='1'
firewall.@defaults[0].flow_offloading_hw='0'
firewall.@defaults[0].fullcone='2'
`)
	turbo := parseUCIShow(`turboacc.global=turboacc
turboacc.global.set='1'
turboacc.config=turboacc
turboacc.config.fastpath='flow_offloading'
turboacc.config.fastpath_fo_hw='0'
turboacc.config.fullcone='2'
turboacc.config.tcpcca='reno'
`)
	f := deriveNetFeatures(fw, turbo, true, true, true, "reno", []string{"reno", "cubic"})
	if !f.USBWANSupported || !f.FlowOffloadingSupported || !f.FlowOffloadingEnabled {
		t.Fatalf("flow/usb feature mismatch: %+v", f)
	}
	if f.FastpathEngine != "flow_offloading" {
		t.Fatalf("fastpath engine mismatch: %q", f.FastpathEngine)
	}
	if f.FullconeMode != 2 || f.FullconeName != "Boardcom Fullcone" || !f.FullconeSupported {
		t.Fatalf("fullcone mismatch: %+v", f)
	}
	if f.TCPCongestionControl != "reno" || !f.RenoSupported || len(f.TCPAvailable) != 2 {
		t.Fatalf("tcp cc mismatch: %+v", f)
	}
}

func TestDeriveNetFeatures360T7(t *testing.T) {
	fw := parseUCIShow(`firewall.@defaults[0]=defaults
firewall.@defaults[0].fullcone='0'
`)
	f := deriveNetFeatures(fw, nil, true, true, true, "cubic", []string{"reno", "cubic"})
	if !f.FullconeSupported || f.FullconeMode != 0 || f.FullconeName != "" {
		t.Fatalf("disabled fullcone mismatch: %+v", f)
	}
	if f.FlowOffloadingEnabled {
		t.Fatalf("flow offloading should be disabled without config: %+v", f)
	}
	if f.TCPCongestionControl != "cubic" || !f.RenoSupported {
		t.Fatalf("tcp cc mismatch: %+v", f)
	}
}
