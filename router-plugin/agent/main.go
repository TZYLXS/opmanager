package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const Version = "1.3.7"

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	switch os.Args[1] {
	case "run":
		cmdRun(os.Args[2:])
	case "status":
		cmdStatus(os.Args[2:])
	case "logs":
		cmdLogs(os.Args[2:])
	case "version":
		fmt.Println(Version)
	case "firewall":
		cmdFirewall(os.Args[2:])
	default:
		usage()
		os.Exit(2)
	}
}

func usage() {
	fmt.Fprintf(os.Stderr, "openwrt-manager-agent %s\n用法:\n  openwrt-manager-agent run [-c /etc/config/openwrt_manager]\n  openwrt-manager-agent status [-c /etc/config/openwrt_manager]\n  openwrt-manager-agent logs [-n 100] [-json] [-c ...]\n  openwrt-manager-agent firewall [-c /etc/config/openwrt_manager]\n  openwrt-manager-agent version\n", Version)
}

func cmdFirewall(args []string) {
	fs := flag.NewFlagSet("firewall", flag.ExitOnError)
	cfgPath := fs.String("c", defaultConfigPath, "配置文件路径")
	_ = fs.Parse(args)
	cfg, err := LoadConfig(*cfgPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "加载配置失败: %v\n", err)
		os.Exit(1)
	}
	if err := applyFirewallRules(cfg); err != nil {
		fmt.Fprintf(os.Stderr, "应用防火墙规则失败: %v\n", err)
		os.Exit(1)
	}
	fmt.Println("firewall rules applied")
}

func cmdRun(args []string) {
	fs := flag.NewFlagSet("run", flag.ExitOnError)
	cfgPath := fs.String("c", defaultConfigPath, "配置文件路径")
	_ = fs.Parse(args)

	cfg, err := LoadConfig(*cfgPath)
	if err != nil {
		logf("ERROR", "加载配置失败: %v", err)
		os.Exit(1)
	}
	if !cfg.Enabled {
		logf("WARN", "插件已禁用（enabled=0），进程退出")
		return
	}
	if cfg.Token == "" {
		logf("WARN", "token 为空：默认插件未下发 Token，/api/v1/status 等接口将返回 503，请在 NAS 管理端注册设备后一键下发 API Token")
	}

	_ = os.WriteFile(pidFilePath, []byte(strconv.Itoa(os.Getpid())+"\n"), 0644)
	defer os.Remove(pidFilePath)

	if err := applyFirewallRules(cfg); err != nil {
		logf("WARN", "自动维护防火墙 8898 放行规则失败: %v", err)
	} else if cfg.FirewallAuto {
		if len(cfg.FirewallWhitelist) == 0 {
			logf("INFO", "已自动放行防火墙 TCP %s（0.0.0.0/0）", listenPort(cfg))
		} else {
			logf("INFO", "已自动放行防火墙 TCP %s（白名单: %s）", listenPort(cfg), strings.Join(cfg.FirewallWhitelist, ","))
		}
	}

	srv := &http.Server{
		Addr:              cfg.Listen,
		Handler:           NewServer(cfg).Handler(),
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       60 * time.Second,
		WriteTimeout:      180 * time.Second,
		IdleTimeout:       60 * time.Second,
	}

	ln, err := net.Listen("tcp", cfg.Listen)
	if err != nil {
		logf("ERROR", "监听 %s 失败: %v", cfg.Listen, err)
		os.Exit(1)
	}
	logf("INFO", "openwrt-manager-agent %s 启动，监听 %s，写操作=%v", Version, cfg.Listen, cfg.AllowWrite)

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	go func() {
		if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			logf("ERROR", "HTTP 服务异常退出: %v", err)
			stop()
		}
	}()
	<-ctx.Done()
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_ = srv.Shutdown(shutdownCtx)
	saveTrafficStateNow()
	logf("INFO", "openwrt-manager-agent 已停止")
}

func cmdStatus(args []string) {
	fs := flag.NewFlagSet("status", flag.ExitOnError)
	cfgPath := fs.String("c", defaultConfigPath, "配置文件路径")
	_ = fs.Parse(args)

	cfg, err := LoadConfig(*cfgPath)
	if err != nil {
		out := map[string]any{"ok": false, "running": false, "version": Version, "error": err.Error()}
		b, _ := json.MarshalIndent(out, "", "  ")
		fmt.Println(string(b))
		os.Exit(1)
	}
	st := map[string]any{
		"ok":                 true,
		"version":            Version,
		"enabled":            cfg.Enabled,
		"running":            probeHealth(cfg.Listen),
		"listen":             cfg.Listen,
		"token_set":          cfg.Token != "",
		"allow_write":        cfg.AllowWrite,
		"log_limit":          cfg.LogLimit,
		"firewall_auto":      cfg.FirewallAuto,
		"firewall_whitelist": cfg.FirewallWhitelist,
		"recent_actions":     readRecentActions(5),
	}
	if pidBytes, err := os.ReadFile(pidFilePath); err == nil {
		if pid, err := strconv.Atoi(strings.TrimSpace(string(pidBytes))); err == nil {
			st["pid"] = pid
		}
	}
	b, _ := json.MarshalIndent(st, "", "  ")
	fmt.Println(string(b))
}

func cmdLogs(args []string) {
	fs := flag.NewFlagSet("logs", flag.ExitOnError)
	cfgPath := fs.String("c", defaultConfigPath, "配置文件路径（兼容保留）")
	lines := fs.Int("n", 100, "返回最后 N 行")
	asJSON := fs.Bool("json", false, "输出 JSON")
	_ = fs.Parse(args)
	_ = cfgPath
	out := readRecentLogs(*lines)
	if *asJSON {
		b, _ := json.MarshalIndent(map[string]any{"ok": true, "lines": out}, "", "  ")
		fmt.Println(string(b))
		return
	}
	for _, l := range out {
		fmt.Println(l)
	}
}

func probeHealth(listen string) bool {
	host, port, err := net.SplitHostPort(listen)
	if err != nil {
		return false
	}
	if host == "" || host == "0.0.0.0" || host == "::" {
		host = "127.0.0.1"
	}
	client := &http.Client{Timeout: 900 * time.Millisecond}
	resp, err := client.Get(fmt.Sprintf("http://%s/api/v1/health", net.JoinHostPort(host, port)))
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	return resp.StatusCode == http.StatusOK
}
