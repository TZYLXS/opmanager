package main

import (
	"reflect"
	"testing"
)

func TestParseFirewallWhitelist(t *testing.T) {
	cases := []struct {
		raw  string
		want []string
	}{
		{"", []string{}},
		{"0.0.0.0/0", []string{}},
		{"*", []string{}},
		{"10.5.4.70", []string{"10.5.4.70/32"}},
		{"10.5.4.70, 192.168.1.0/24;bad, 10.5.4.70", []string{"10.5.4.70/32", "192.168.1.0/24"}},
		{"2001:db8::1", []string{}},
	}
	for _, tc := range cases {
		got := parseFirewallWhitelist(tc.raw)
		if !reflect.DeepEqual(got, tc.want) {
			t.Errorf("parseFirewallWhitelist(%q) = %#v, want %#v", tc.raw, got, tc.want)
		}
	}
}

func TestDesiredFirewallRules(t *testing.T) {
	cfg := &Config{Listen: "0.0.0.0:8898", FirewallAuto: true}
	rules := desiredFirewallRules(cfg)
	if len(rules) != 1 || rules[0].Name != "openwrt-manager-agent-8898" || rules[0].SrcIP != "" {
		t.Fatalf("unexpected open rules: %#v", rules)
	}
	cfg.FirewallWhitelist = []string{"10.5.4.70/32", "192.168.1.0/24"}
	rules = desiredFirewallRules(cfg)
	if len(rules) != 2 ||
		rules[0].Name != "openwrt-manager-agent-8898" || rules[0].SrcIP != "10.5.4.70/32" ||
		rules[1].Name != "openwrt-manager-agent-8898-2" || rules[1].SrcIP != "192.168.1.0/24" {
		t.Fatalf("unexpected whitelist rules: %#v", rules)
	}
	cfg.FirewallAuto = false
	if rules := desiredFirewallRules(cfg); len(rules) != 0 {
		t.Fatalf("expected no rules when firewall_auto=0, got %#v", rules)
	}
}

func TestFirewallRulesMatch(t *testing.T) {
	show := "firewall.openwrt_manager_agent_rule_0=rule\n" +
		"firewall.openwrt_manager_agent_rule_0.name='openwrt-manager-agent-8898'\n" +
		"firewall.openwrt_manager_agent_rule_0.family='ipv4'\n" +
		"firewall.openwrt_manager_agent_rule_0.src='wan'\n" +
		"firewall.openwrt_manager_agent_rule_0.proto='tcp'\n" +
		"firewall.openwrt_manager_agent_rule_0.dest_port='8898'\n" +
		"firewall.openwrt_manager_agent_rule_0.target='ACCEPT'\n"
	sections := parseFirewallUCIShow(show)
	cfg := &Config{Listen: "0.0.0.0:8898", FirewallAuto: true}
	if !firewallRulesMatch(sections, desiredFirewallRules(cfg), "8898") {
		t.Fatal("expected existing open rule to match")
	}
	cfg.FirewallWhitelist = []string{"10.5.4.70/32"}
	if firewallRulesMatch(sections, desiredFirewallRules(cfg), "8898") {
		t.Fatal("expected whitelist config not to match open rule")
	}
	// 旧版手工规则不应被误认为受管规则，但也不应匹配。
	old := parseFirewallUCIShow("firewall.old=rule\nfirewall.old.name='openwrt-manager-lite-8898'\nfirewall.old.src='wan'\n")
	cfg2 := &Config{Listen: "0.0.0.0:8898", FirewallAuto: false}
	if !firewallRulesMatch(old, desiredFirewallRules(cfg2), "8898") {
		t.Fatal("unrelated rule should not block no-op check")
	}
}

func TestSourceAllowed(t *testing.T) {
	cfg := &Config{FirewallWhitelist: parseFirewallWhitelist("10.5.4.70,192.168.1.0/24")}
	if !sourceAllowed(cfg, "10.5.4.70:12345") {
		t.Fatal("whitelisted IP should be allowed")
	}
	if !sourceAllowed(cfg, "192.168.1.193:8888") {
		t.Fatal("whitelisted CIDR should be allowed")
	}
	if sourceAllowed(cfg, "192.168.2.10:8888") {
		t.Fatal("non-whitelisted IP should be denied")
	}
	if !sourceAllowed(cfg, "127.0.0.1:9999") {
		t.Fatal("loopback should always be allowed")
	}
	open := &Config{}
	if !sourceAllowed(open, "203.0.113.9:4567") {
		t.Fatal("empty whitelist should allow all")
	}
}
