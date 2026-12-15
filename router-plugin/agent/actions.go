package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

type HTTPError struct {
	Status  int
	Code    string
	Message string
}

func (e *HTTPError) Error() string { return e.Message }

func httpErr(status int, code, msg string) *HTTPError {
	return &HTTPError{Status: status, Code: code, Message: msg}
}

func executeAction(cfg *Config, req ActionRequest) (map[string]any, error) {
	if !cfg.AllowWrite {
		return nil, httpErr(403, "write_disabled", "插件配置已关闭写操作（allow_write=0）")
	}
	switch req.Action {
	case "reboot":
		return actionReboot(req)
	case "wifi_reload":
		return actionWifiReload(req)
	case "set_wifi":
		return actionSetWifi(req)
	case "wol":
		return actionWol(req)
	default:
		return nil, httpErr(400, "unsupported_action", fmt.Sprintf("不支持的 action: %s", req.Action))
	}
}

func actionReboot(req ActionRequest) (map[string]any, error) {
	if !req.Confirm && !req.DryRun {
		return nil, httpErr(400, "confirm_required", "重启操作需要 confirm=true")
	}
	if req.DryRun {
		return map[string]any{"dry_run": true, "planned": []string{"reboot"}}, nil
	}
	go func() {
		time.Sleep(700 * time.Millisecond)
		_, _, _ = runCommand(5*time.Second, "reboot")
	}()
	return map[string]any{"accepted": true, "message": "设备将在 1 秒内重启"}, nil
}

func doWifiReload() (int64, string, error) {
	bin := lookPath("wifi")
	if bin == "" {
		return 0, "", fmt.Errorf("未找到 wifi 命令")
	}
	start := time.Now()
	out, errOut, err := runCommand(25*time.Second, bin, "reload")
	took := time.Since(start).Milliseconds()
	if err != nil {
		msg := firstNonEmpty(errOut, out)
		if msg != "" {
			return took, out, fmt.Errorf("%v (%s)", err, truncate(msg, 200))
		}
		return took, out, err
	}
	return took, out, nil
}

func actionWifiReload(req ActionRequest) (map[string]any, error) {
	if req.DryRun {
		return map[string]any{"dry_run": true, "planned": []string{"wifi reload"}}, nil
	}
	took, out, err := doWifiReload()
	if err != nil {
		return nil, httpErr(500, "wifi_reload_failed", err.Error())
	}
	return map[string]any{
		"accepted": true,
		"reloaded": true,
		"took_ms":  took,
		"output":   truncate(out, 200),
	}, nil
}

type uciChange struct {
	Section string
	Option  string
	Value   string
	Secret  bool
}

func actionSetWifi(req ActionRequest) (map[string]any, error) {
	out, errOut, err := runCommand(4*time.Second, "uci", "-q", "show", "wireless")
	if err != nil {
		return nil, httpErr(500, "uci_failed", fmt.Sprintf("读取 wireless 配置失败: %v %s", err, truncate(errOut, 120)))
	}
	cfgShow := parseUCIShow(out)

	band := normalizeBandToken(paramString(req.Params, "band"))
	if band == "" {
		return nil, httpErr(400, "invalid_band", "band 必须是 2.4G 或 5G")
	}
	radio := ""
	for _, secName := range cfgShow.Order {
		sec := cfgShow.Secs[secName]
		if sec.Type == "wifi-device" && bandFromRadio(sec) == band {
			radio = secName
			break
		}
	}
	if radio == "" {
		return nil, httpErr(400, "radio_not_found", fmt.Sprintf("未找到 %s 频段的无线射频", formatBand(band)))
	}
	iface := ""
	for _, secName := range cfgShow.Order {
		sec := cfgShow.Secs[secName]
		if sec.Type == "wifi-iface" && sec.Opts["device"] == radio {
			if iface == "" {
				iface = secName
			}
			if sec.Opts["mode"] == "" || sec.Opts["mode"] == "ap" {
				iface = secName
				break
			}
		}
	}
	if iface == "" {
		return nil, httpErr(400, "iface_not_found", "未找到该射频对应的 Wi-Fi 接口")
	}

	var changes []uciChange
	if _, has := req.Params["ssid"]; has {
		ssid := strings.TrimSpace(paramString(req.Params, "ssid"))
		if ssid == "" {
			return nil, httpErr(400, "invalid_ssid", "SSID 不能为空")
		}
		if utf8.RuneCountInString(ssid) > 32 || len(ssid) > 32 {
			return nil, httpErr(400, "invalid_ssid", "SSID 不能超过 32 字节")
		}
		for _, r := range ssid {
			if r < 0x20 || r == 0x7f {
				return nil, httpErr(400, "invalid_ssid", "SSID 不能包含控制字符")
			}
		}
		changes = append(changes, uciChange{Section: iface, Option: "ssid", Value: ssid})
	}
	if _, has := req.Params["channel"]; has {
		channel := strings.TrimSpace(paramString(req.Params, "channel"))
		if channel != "auto" {
			n, err := strconv.Atoi(channel)
			if err != nil || n < 1 || n > 196 {
				return nil, httpErr(400, "invalid_channel", "channel 必须是 auto 或 1-196 的整数")
			}
		}
		changes = append(changes, uciChange{Section: radio, Option: "channel", Value: channel})
	}
	if _, has := req.Params["enabled"]; has {
		enabled := jsonBool(req.Params["enabled"])
		disabled := "0"
		if !enabled {
			disabled = "1"
		}
		changes = append(changes, uciChange{Section: radio, Option: "disabled", Value: disabled})
	}
	if _, has := req.Params["key"]; has {
		key := paramString(req.Params, "key")
		if key != "" {
			if len(key) < 8 || len(key) > 63 {
				return nil, httpErr(400, "invalid_key", "Wi-Fi 密码长度必须在 8-63 个字符之间")
			}
			for i := 0; i < len(key); i++ {
				if key[i] < 32 || key[i] > 126 {
					return nil, httpErr(400, "invalid_key", "Wi-Fi 密码只能包含可打印 ASCII 字符")
				}
			}
			changes = append(changes, uciChange{Section: iface, Option: "encryption", Value: "psk2"})
			changes = append(changes, uciChange{Section: iface, Option: "key", Value: key, Secret: true})
		}
	}
	if len(changes) == 0 {
		return nil, httpErr(400, "no_changes", "没有需要修改的参数（支持 ssid / channel / enabled / key）")
	}

	publicChanges := make([]map[string]any, 0, len(changes))
	for _, ch := range changes {
		v := ch.Value
		if ch.Secret {
			v = "******"
		}
		publicChanges = append(publicChanges, map[string]any{
			"section": ch.Section,
			"option":  ch.Option,
			"value":   v,
		})
	}
	if req.DryRun {
		return map[string]any{
			"dry_run": true,
			"radio":   radio,
			"iface":   iface,
			"planned": publicChanges,
		}, nil
	}

	for _, ch := range changes {
		arg := fmt.Sprintf("wireless.%s.%s=%s", ch.Section, ch.Option, ch.Value)
		if _, errOut, err := runCommand(4*time.Second, "uci", "set", arg); err != nil {
			return nil, httpErr(500, "uci_set_failed", fmt.Sprintf("uci set 失败: %v %s", err, truncate(errOut, 120)))
		}
	}
	if _, errOut, err := runCommand(4*time.Second, "uci", "commit", "wireless"); err != nil {
		return nil, httpErr(500, "uci_commit_failed", fmt.Sprintf("uci commit 失败: %v %s", err, truncate(errOut, 120)))
	}
	took, outReload, err := doWifiReload()
	if err != nil {
		return nil, httpErr(500, "wifi_reload_failed", "配置已提交但 wifi reload 失败: "+err.Error()+"; 请检查 /etc/config/wireless")
	}
	return map[string]any{
		"accepted": true,
		"radio":    radio,
		"iface":    iface,
		"changes":  publicChanges,
		"reloaded": true,
		"took_ms":  took,
		"output":   truncate(outReload, 200),
	}, nil
}

func actionWol(req ActionRequest) (map[string]any, error) {
	macRaw := paramString(req.Params, "mac")
	mac := normalizeMAC(macRaw)
	if mac == "" {
		return nil, httpErr(400, "invalid_mac", "MAC 地址格式无效（例：AA:BB:CC:DD:EE:FF）")
	}
	if req.DryRun {
		return map[string]any{"dry_run": true, "mac": mac, "planned": []string{"wol " + mac}}, nil
	}
	targets, err := sendMagicPacket(mac)
	if err != nil {
		return nil, httpErr(500, "wol_failed", err.Error())
	}
	return map[string]any{"accepted": true, "mac": mac, "sent_to": targets}, nil
}

func sendMagicPacket(mac string) ([]string, error) {
	clean := strings.ReplaceAll(mac, ":", "")
	hw, err := hex.DecodeString(clean)
	if err != nil || len(hw) != 6 {
		return nil, fmt.Errorf("MAC 地址解码失败")
	}
	pkt := make([]byte, 0, 102)
	for i := 0; i < 6; i++ {
		pkt = append(pkt, 0xFF)
	}
	for i := 0; i < 16; i++ {
		pkt = append(pkt, hw...)
	}

	broadcasts := []net.IP{net.IPv4bcast}
	seen := map[string]bool{"255.255.255.255": true}
	if addrs, err := net.InterfaceAddrs(); err == nil {
		for _, a := range addrs {
			ipn, ok := a.(*net.IPNet)
			if !ok {
				continue
			}
			v4 := ipn.IP.To4()
			if v4 == nil || v4.IsLoopback() || len(ipn.Mask) != 4 {
				continue
			}
			b := make(net.IP, 4)
			for i := 0; i < 4; i++ {
				b[i] = v4[i] | ^ipn.Mask[i]
			}
			key := b.String()
			if !seen[key] {
				seen[key] = true
				broadcasts = append(broadcasts, b)
			}
		}
	}

	conn, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4zero, Port: 0})
	if err != nil {
		return nil, fmt.Errorf("创建 UDP 套接字失败: %w", err)
	}
	defer conn.Close()
	if rc, err := conn.SyscallConn(); err == nil {
		_ = rc.Control(func(fd uintptr) {
			_ = setBroadcast(fd)
		})
	}
	var sent []string
	for _, ip := range broadcasts {
		addr := &net.UDPAddr{IP: ip, Port: 9}
		if _, err := conn.WriteToUDP(pkt, addr); err == nil {
			sent = append(sent, addr.String())
		}
	}
	if len(sent) == 0 {
		return nil, fmt.Errorf("魔包发送失败（无可用广播地址）")
	}
	return sent, nil
}

func buildBackupArchive() (string, []byte, error) {
	type backupFile struct {
		Path string
		Name string
	}
	files := []backupFile{
		{"/etc/config/network", "etc/config/network"},
		{"/etc/config/wireless", "etc/config/wireless"},
		{"/etc/config/dhcp", "etc/config/dhcp"},
		{"/etc/config/firewall", "etc/config/firewall"},
		{"/etc/config/system", "etc/config/system"},
		{"/etc/config/openwrt_manager", "etc/config/openwrt_manager"},
		{"/etc/openwrt_release", "etc/openwrt_release"},
		{"/etc/openwrt_version", "etc/openwrt_version"},
	}
	now := time.Now()
	meta, _ := json.MarshalIndent(map[string]any{
		"created_at":    now.Format(time.RFC3339),
		"agent_version": Version,
		"hostname":      readFileString("/proc/sys/kernel/hostname"),
		"model":         readFileString("/proc/device-tree/model"),
		"note":          "OpenWRT/QWRT backup generated by openwrt-manager-agent; contains Wi-Fi keys & router password hashes, store securely",
	}, "", "  ")

	var buf bytes.Buffer
	gz := gzip.NewWriter(&buf)
	tw := tar.NewWriter(gz)

	writeEntry := func(name string, mode int64, data []byte) error {
		hdr := &tar.Header{
			Name:    name,
			Mode:    mode,
			Size:    int64(len(data)),
			ModTime: now,
		}
		if err := tw.WriteHeader(hdr); err != nil {
			return err
		}
		_, err := tw.Write(data)
		return err
	}

	if err := writeEntry("meta.json", 0600, meta); err != nil {
		return "", nil, err
	}
	included := 0
	for _, f := range files {
		data, err := os.ReadFile(f.Path)
		if err != nil {
			continue
		}
		if err := writeEntry(f.Name, 0600, data); err != nil {
			return "", nil, err
		}
		included++
	}
	if included == 0 {
		return "", nil, fmt.Errorf("没有可备份的配置文件")
	}
	if err := tw.Close(); err != nil {
		return "", nil, err
	}
	if err := gz.Close(); err != nil {
		return "", nil, err
	}
	filename := fmt.Sprintf("openwrt-manager-backup-%s.tar.gz", now.Format("20060102-150405"))
	return filename, buf.Bytes(), nil
}

func paramString(params map[string]any, key string) string {
	if params == nil {
		return ""
	}
	v, ok := params[key]
	if !ok || v == nil {
		return ""
	}
	switch t := v.(type) {
	case string:
		return t
	case json.Number:
		return t.String()
	case float64:
		return strconv.FormatFloat(t, 'f', -1, 64)
	case int:
		return strconv.Itoa(t)
	case bool:
		if t {
			return "1"
		}
		return "0"
	default:
		return fmt.Sprintf("%v", t)
	}
}

func truncate(s string, max int) string {
	if len(s) <= max {
		return s
	}
	return s[:max] + "..."
}
