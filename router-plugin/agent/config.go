package main

import (
	"bufio"
	"fmt"
	"os"
	"strings"
)

const (
	defaultConfigPath = "/etc/config/openwrt_manager"
	defaultListen     = "0.0.0.0:8898"
	defaultLogLimit   = 200
	pidFilePath       = "/tmp/openwrt-manager-agent.pid"
	auditFilePath     = "/tmp/openwrt-manager-agent.actions.jsonl"
	logFilePath       = "/tmp/openwrt-manager-agent.log"
)

// Config 是 /etc/config/openwrt_manager 的解析结果。
// 默认值保证配置文件缺项时仍可运行。
type Config struct {
	Path       string
	Enabled    bool
	Listen     string
	Token      string
	AllowWrite bool
	LogLimit   int
}

func DefaultConfig() *Config {
	return &Config{
		Path:       defaultConfigPath,
		Enabled:    true,
		Listen:     defaultListen,
		Token:      "",
		AllowWrite: true,
		LogLimit:   defaultLogLimit,
	}
}

func LoadConfig(path string) (*Config, error) {
	cfg := DefaultConfig()
	if path == "" {
		path = defaultConfigPath
	}
	cfg.Path = path
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("读取配置 %s 失败: %w", path, err)
	}
	sections := parseUCI(string(data))
	mainSec := sections["main"]
	if mainSec == nil {
		// 兼容未命名 section（config manager）
		for _, sec := range sections {
			mainSec = sec
			break
		}
	}
	if mainSec == nil {
		return cfg, nil
	}
	if v, ok := mainSec["enabled"]; ok {
		cfg.Enabled = parseUCITrue(v)
	}
	if v, ok := mainSec["listen"]; ok && strings.TrimSpace(v) != "" {
		cfg.Listen = normalizeListen(strings.TrimSpace(v))
	}
	if v, ok := mainSec["token"]; ok {
		cfg.Token = strings.TrimSpace(v)
	}
	if v, ok := mainSec["allow_write"]; ok {
		cfg.AllowWrite = parseUCITrue(v)
	}
	if v, ok := mainSec["log_limit"]; ok {
		var n int
		if _, err := fmt.Sscanf(strings.TrimSpace(v), "%d", &n); err == nil && n > 0 {
			cfg.LogLimit = n
		}
	}
	return cfg, nil
}

func normalizeListen(v string) string {
	if strings.HasPrefix(v, ":") {
		return "0.0.0.0" + v
	}
	if !strings.Contains(v, ":") {
		return v + ":8898"
	}
	return v
}

func parseUCITrue(v string) bool {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "1", "true", "yes", "on", "enabled":
		return true
	default:
		return false
	}
}

// parseUCI 解析简单 UCI 配置文件，返回 sectionName -> option -> value。
// 只支持 option 与 config，忽略 list（本插件配置不需要 list）。
func parseUCI(data string) map[string]map[string]string {
	out := map[string]map[string]string{}
	var current map[string]string
	sc := bufio.NewScanner(strings.NewReader(data))
	anonCount := 0
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		fields := splitUCIWords(line)
		if len(fields) < 2 {
			continue
		}
		switch fields[0] {
		case "config":
			anonCount++
			name := ""
			if len(fields) >= 3 {
				name = fields[2]
			}
			if name == "" {
				name = fmt.Sprintf("@%s[%d]", fields[1], anonCount-1)
			}
			current = map[string]string{}
			curType := fields[1]
			current["__type"] = curType
			out[name] = current
		case "option":
			if current == nil || len(fields) < 3 {
				continue
			}
			current[fields[1]] = fields[2]
		}
	}
	return out
}

// splitUCIWords 按空白切分，支持单/双引号包裹的值，并去掉引号。
func splitUCIWords(s string) []string {
	var fields []string
	var cur strings.Builder
	inQuote := byte(0)
	hasToken := false
	for i := 0; i < len(s); i++ {
		c := s[i]
		if inQuote != 0 {
			if c == inQuote {
				inQuote = 0
			} else if c == '\\' && inQuote == '"' && i+1 < len(s) {
				i++
				cur.WriteByte(s[i])
			} else {
				cur.WriteByte(c)
			}
			continue
		}
		switch c {
		case ' ', '\t':
			if hasToken {
				fields = append(fields, cur.String())
				cur.Reset()
				hasToken = false
			}
		case '\'', '"':
			inQuote = c
			hasToken = true
		case '#':
			if hasToken {
				fields = append(fields, cur.String())
			}
			return fields
		default:
			cur.WriteByte(c)
			hasToken = true
		}
	}
	if hasToken {
		fields = append(fields, cur.String())
	}
	return fields
}
