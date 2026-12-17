package main

import (
	"fmt"
	"net"
	"sort"
	"strconv"
	"strings"
	"time"
)

const (
	firewallRulePrefix        = "openwrt-manager-agent-"
	firewallRuleSectionPrefix = "openwrt_manager_agent_rule_"
)

type firewallRuleSpec struct {
	Name  string
	SrcIP string
}

func listenPort(cfg *Config) string {
	if cfg != nil {
		if _, port, err := net.SplitHostPort(strings.TrimSpace(cfg.Listen)); err == nil && port != "" {
			return port
		}
	}
	return "8898"
}

func desiredFirewallRules(cfg *Config) []firewallRuleSpec {
	if cfg == nil || !cfg.FirewallAuto {
		return nil
	}
	port := listenPort(cfg)
	base := firewallRulePrefix + port
	if len(cfg.FirewallWhitelist) == 0 {
		return []firewallRuleSpec{{Name: base}}
	}
	rules := make([]firewallRuleSpec, 0, len(cfg.FirewallWhitelist))
	for idx, cidr := range cfg.FirewallWhitelist {
		name := base
		if idx > 0 {
			name = fmt.Sprintf("%s-%d", base, idx+1)
		}
		rules = append(rules, firewallRuleSpec{Name: name, SrcIP: cidr})
	}
	return rules
}

func parseFirewallUCIShow(out string) map[string]map[string]string {
	sections := map[string]map[string]string{}
	for _, line := range strings.Split(out, "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		lhs, rhs, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		lhs = strings.TrimSpace(lhs)
		if !strings.HasPrefix(lhs, "firewall.") {
			continue
		}
		rest := strings.TrimPrefix(lhs, "firewall.")
		if rest == "" {
			continue
		}
		if idx := strings.Index(rest, "."); idx >= 0 {
			sec, opt := rest[:idx], rest[idx+1:]
			if sec == "" || opt == "" {
				continue
			}
			if sections[sec] == nil {
				sections[sec] = map[string]string{}
			}
			sections[sec][opt] = strings.Join(splitUCIShowValues(strings.TrimSpace(rhs)), " ")
		} else {
			if sections[rest] == nil {
				sections[rest] = map[string]string{}
			}
			sections[rest]["__type"] = strings.Join(splitUCIShowValues(strings.TrimSpace(rhs)), " ")
		}
	}
	return sections
}

func isManagedFirewallSection(sec string, opts map[string]string) bool {
	if strings.HasPrefix(sec, firewallRuleSectionPrefix) {
		return true
	}
	return strings.HasPrefix(strings.TrimSpace(opts["name"]), firewallRulePrefix)
}

func firewallRulesMatch(sections map[string]map[string]string, desired []firewallRuleSpec, port string) bool {
	managedSections := 0
	byName := map[string][]map[string]string{}
	for sec, opts := range sections {
		if !isManagedFirewallSection(sec, opts) {
			continue
		}
		managedSections++
		name := strings.TrimSpace(opts["name"])
		byName[name] = append(byName[name], opts)
	}
	if managedSections != len(desired) {
		return false
	}
	for _, spec := range desired {
		list := byName[spec.Name]
		if len(list) != 1 {
			return false
		}
		opts := list[0]
		if strings.TrimSpace(opts["src"]) != "wan" ||
			strings.TrimSpace(opts["proto"]) != "tcp" ||
			strings.TrimSpace(opts["dest_port"]) != port ||
			strings.TrimSpace(opts["target"]) != "ACCEPT" ||
			strings.TrimSpace(opts["family"]) != "ipv4" {
			return false
		}
		if strings.TrimSpace(opts["src_ip"]) != spec.SrcIP {
			return false
		}
	}
	return true
}

func anonymousRuleIndex(sec string) (int, bool) {
	sec = strings.TrimSpace(sec)
	if !strings.HasPrefix(sec, "@rule[") || !strings.HasSuffix(sec, "]") {
		return 0, false
	}
	idxStr := strings.TrimSuffix(strings.TrimPrefix(sec, "@rule["), "]")
	n, err := strconv.Atoi(idxStr)
	if err != nil {
		return 0, false
	}
	return n, true
}

func deleteFirewallSections(sections []string) {
	type delItem struct {
		sec   string
		anon  bool
		index int
	}
	items := make([]delItem, 0, len(sections))
	for _, sec := range sections {
		idx, anon := anonymousRuleIndex(sec)
		items = append(items, delItem{sec: sec, anon: anon, index: idx})
	}
	// 匿名 @rule[N] 必须从大索引往小删除，避免删除过程中索引前移。
	sort.SliceStable(items, func(i, j int) bool {
		if items[i].anon != items[j].anon {
			return items[i].anon
		}
		if items[i].anon && items[j].anon {
			return items[i].index > items[j].index
		}
		return items[i].sec < items[j].sec
	})
	for _, item := range items {
		_, _, _ = runCommand(4*time.Second, "uci", "-q", "delete", "firewall."+item.sec)
	}
}

func setFirewallOption(section, option, value string) error {
	_, errOut, err := runCommand(4*time.Second, "uci", "set", "firewall."+section+"."+option+"="+value)
	if err != nil {
		return fmt.Errorf("设置 firewall.%s.%s 失败: %v %s", section, option, err, errOut)
	}
	return nil
}

// applyFirewallRules 让插件启动时自动维护 8898 放行规则。
// firewall_auto=0 时只清理本插件自己创建的规则；白名单为空时放行 0.0.0.0/0。
func applyFirewallRules(cfg *Config) error {
	if cfg == nil {
		return nil
	}
	if isMerlinPlatform() {
		return applyMerlinFirewallRules(cfg)
	}
	if lookPath("uci") == "" {
		return fmt.Errorf("未找到 uci 命令")
	}
	if !fileExists("/etc/config/firewall") {
		if !cfg.FirewallAuto {
			return nil
		}
		return fmt.Errorf("/etc/config/firewall 不存在，无法修改防火墙")
	}
	out, errOut, err := runCommand(4*time.Second, "uci", "-q", "show", "firewall")
	if err != nil {
		return fmt.Errorf("读取 firewall 配置失败: %v %s", err, errOut)
	}
	sections := parseFirewallUCIShow(out)
	port := listenPort(cfg)
	desired := desiredFirewallRules(cfg)
	if firewallRulesMatch(sections, desired, port) {
		return nil
	}

	managed := make([]string, 0)
	for sec, opts := range sections {
		if isManagedFirewallSection(sec, opts) {
			managed = append(managed, sec)
		}
	}
	deleteFirewallSections(managed)
	// 清理可能残留的固定命名 section（即使 name 选项丢失也能重建）。
	for i := 0; i < 8; i++ {
		_, _, _ = runCommand(4*time.Second, "uci", "-q", "delete", fmt.Sprintf("firewall.%s%d", firewallRuleSectionPrefix, i))
	}

	for idx, spec := range desired {
		sec := fmt.Sprintf("%s%d", firewallRuleSectionPrefix, idx)
		if _, errOut, err := runCommand(4*time.Second, "uci", "set", "firewall."+sec+"=rule"); err != nil {
			return fmt.Errorf("创建防火墙规则 %s 失败: %v %s", spec.Name, err, errOut)
		}
		if err := setFirewallOption(sec, "name", spec.Name); err != nil {
			return err
		}
		if err := setFirewallOption(sec, "family", "ipv4"); err != nil {
			return err
		}
		if err := setFirewallOption(sec, "src", "wan"); err != nil {
			return err
		}
		if err := setFirewallOption(sec, "proto", "tcp"); err != nil {
			return err
		}
		if err := setFirewallOption(sec, "dest_port", port); err != nil {
			return err
		}
		if err := setFirewallOption(sec, "target", "ACCEPT"); err != nil {
			return err
		}
		if spec.SrcIP != "" {
			if err := setFirewallOption(sec, "src_ip", spec.SrcIP); err != nil {
				return err
			}
		}
	}
	if _, errOut, err := runCommand(5*time.Second, "uci", "commit", "firewall"); err != nil {
		return fmt.Errorf("提交 firewall 配置失败: %v %s", err, errOut)
	}
	if fileExists("/etc/init.d/firewall") {
		if _, errOut, err := runCommand(20*time.Second, "/etc/init.d/firewall", "reload"); err != nil {
			return fmt.Errorf("重载防火墙失败（规则已写入配置）: %v %s", err, errOut)
		}
	}
	return nil
}

func remoteIP(addr string) net.IP {
	addr = strings.TrimSpace(addr)
	if addr == "" {
		return nil
	}
	host := addr
	if h, _, err := net.SplitHostPort(addr); err == nil {
		host = h
	}
	host = strings.Trim(host, "[]")
	ip := net.ParseIP(host)
	if ip == nil {
		return nil
	}
	if v4 := ip.To4(); v4 != nil {
		return v4
	}
	return ip
}

// sourceAllowed 按 firewall_whitelist 检查 HTTP 来源；白名单为空或 0.0.0.0/0 时放行全部。
func sourceAllowed(cfg *Config, remote string) bool {
	if cfg == nil || len(cfg.FirewallWhitelist) == 0 {
		return true
	}
	ip := remoteIP(remote)
	if ip == nil {
		return false
	}
	if ip.IsLoopback() {
		return true
	}
	ip4 := ip.To4()
	if ip4 == nil {
		return false
	}
	for _, entry := range cfg.FirewallWhitelist {
		_, network, err := net.ParseCIDR(entry)
		if err != nil {
			if single := net.ParseIP(entry); single != nil && ip.Equal(single) {
				return true
			}
			continue
		}
		if network.Contains(ip4) {
			return true
		}
	}
	return false
}
