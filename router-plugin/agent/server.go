package main

import (
	"crypto/subtle"
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"
)

type Server struct {
	cfg *Config
}

func NewServer(cfg *Config) *Server {
	return &Server{cfg: cfg}
}

type statusWriter struct {
	http.ResponseWriter
	status int
}

func (w *statusWriter) WriteHeader(code int) {
	if w.status == 0 {
		w.status = code
	}
	w.ResponseWriter.WriteHeader(code)
}

func (w *statusWriter) Write(b []byte) (int, error) {
	if w.status == 0 {
		w.status = http.StatusOK
	}
	return w.ResponseWriter.Write(b)
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	enc := json.NewEncoder(w)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(v)
}

func (s *Server) Handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		if !sourceAllowed(s.cfg, r.RemoteAddr) {
			logf("WARN", "blocked %s %s from %s（不在防火墙白名单）", r.Method, r.URL.Path, r.RemoteAddr)
			writeJSON(w, http.StatusForbidden, map[string]any{
				"ok":    false,
				"code":  "ip_not_allowed",
				"error": "来源 IP 不在插件白名单中",
			})
			return
		}
		sw := &statusWriter{ResponseWriter: w}
		s.route(sw, r)
		status := sw.status
		if status == 0 {
			status = 200
		}
		if r.URL.Path != "/api/v1/health" {
			logf("INFO", "%s %s -> %d (%dms) from %s", r.Method, r.URL.Path, status, time.Since(start).Milliseconds(), r.RemoteAddr)
		}
	})
}

func (s *Server) route(w http.ResponseWriter, r *http.Request) {
	switch r.URL.Path {
	case "/api/v1/health":
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "code": "method_not_allowed", "error": "只支持 GET"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":               true,
			"service":          "openwrt-manager-agent",
			"version":          Version,
			"bridge":           true,
			"token_configured": strings.TrimSpace(s.cfg.Token) != "",
		})
		return
	case "/api/v1/register":
		s.handleRegister(w, r)
		return
	case "/api/v1/status", "/api/v1/backup", "/api/v1/action", "/api/v1/version", "/api/v1/traffic", "/api/v1/packages", "/api/v1/packages/install", "/api/v1/packages/remove", "/api/v1/network", "/api/v1/bridge/identity", "/api/v1/bridge/peers":
		// 以下均需鉴权
	default:
		writeJSON(w, http.StatusNotFound, map[string]any{"ok": false, "code": "not_found", "error": "not found"})
		return
	}

	if !s.authorize(w, r) {
		return
	}

	switch r.URL.Path {
	case "/api/v1/status":
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "code": "method_not_allowed", "error": "只支持 GET"})
			return
		}
		snap := collectSnapshot(s.cfg)
		writeJSON(w, http.StatusOK, snap)
	case "/api/v1/version":
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "version": Version})
	case "/api/v1/traffic":
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "code": "method_not_allowed", "error": "只支持 GET"})
			return
		}
		writeJSON(w, http.StatusOK, trafficStateResponse())
	case "/api/v1/packages":
		s.handlePackages(w, r)
	case "/api/v1/packages/install":
		s.handlePackageInstall(w, r)
	case "/api/v1/packages/remove":
		s.handlePackageRemove(w, r)
	case "/api/v1/network":
		s.handleNetwork(w, r)
	case "/api/v1/bridge/identity":
		s.handleBridgeIdentity(w, r)
	case "/api/v1/bridge/peers":
		s.handleBridgePeers(w, r)
	case "/api/v1/backup":
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "code": "method_not_allowed", "error": "只支持 GET"})
			return
		}
		s.handleBackup(w, r)
	case "/api/v1/action":
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "code": "method_not_allowed", "error": "只支持 POST"})
			return
		}
		s.handleAction(w, r)
	}
}

func requestToken(r *http.Request) string {
	tok := strings.TrimSpace(r.Header.Get("X-Agent-Token"))
	if tok == "" {
		if auth := strings.TrimSpace(r.Header.Get("Authorization")); strings.HasPrefix(strings.ToLower(auth), "bearer ") {
			tok = strings.TrimSpace(auth[7:])
		}
	}
	return tok
}

func validAgentToken(tok string) bool {
	if len(tok) < 8 || len(tok) > 512 {
		return false
	}
	for i := 0; i < len(tok); i++ {
		if tok[i] < 0x21 || tok[i] > 0x7e {
			return false
		}
	}
	return true
}

// handleRegister 处理默认无 Token 插件的首次注册，以及携带当前 Token 的轮换。
// 已配置 Token 时未携带正确当前 Token 的请求会被拒绝。
func (s *Server) handleRegister(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "code": "method_not_allowed", "error": "只支持 POST"})
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, 16<<10)
	var req struct {
		Token string `json:"token"`
	}
	dec := json.NewDecoder(r.Body)
	if err := dec.Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "code": "bad_request", "error": "请求体不是合法 JSON: " + err.Error()})
		return
	}
	tok := strings.TrimSpace(req.Token)
	if !validAgentToken(tok) {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "code": "invalid_token", "error": "Token 长度需为 8-512 且仅包含可打印 ASCII 字符（不含空白）"})
		return
	}
	current := strings.TrimSpace(s.cfg.Token)
	if current != "" {
		given := requestToken(r)
		if subtle.ConstantTimeCompare([]byte(given), []byte(current)) != 1 {
			writeJSON(w, http.StatusConflict, map[string]any{
				"ok":    false,
				"code":  "already_registered",
				"error": "插件已配置 Token，首次注册接口已关闭；轮换需携带当前 Token",
			})
			return
		}
	}
	if isMerlinPlatform() {
		if err := persistMerlinToken(s.cfg.Path, tok); err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "code": "token_write_failed", "error": "写入 Token 失败: " + err.Error()})
			return
		}
	} else {
		if _, errOut, err := runCommand(4*time.Second, "uci", "set", "openwrt_manager.main.token="+tok); err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "code": "uci_set_failed", "error": "写入 Token 失败: " + err.Error() + " " + errOut})
			return
		}
		if _, errOut, err := runCommand(4*time.Second, "uci", "commit", "openwrt_manager"); err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "code": "uci_commit_failed", "error": "提交配置失败: " + err.Error() + " " + errOut})
			return
		}
		_, _, _ = runCommand(2*time.Second, "chmod", "600", "/etc/config/openwrt_manager")
	}
	s.cfg.Token = tok
	logf("INFO", "API token registered from %s (rotate=%v)", r.RemoteAddr, current != "")
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":               true,
		"registered":       true,
		"rotated":          current != "",
		"token_configured": true,
		"version":          Version,
	})
}

func (s *Server) authorize(w http.ResponseWriter, r *http.Request) bool {
	if s.cfg.Token == "" {
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{
			"ok":    false,
			"code":  "token_not_configured",
			"error": "插件尚未下发 Token，请在 NAS 管理端注册设备后点击“一键下发 API Token”",
		})
		return false
	}
	tok := requestToken(r)
	if subtle.ConstantTimeCompare([]byte(tok), []byte(s.cfg.Token)) != 1 {
		logf("WARN", "unauthorized %s %s from %s", r.Method, r.URL.Path, r.RemoteAddr)
		writeJSON(w, http.StatusUnauthorized, map[string]any{"ok": false, "code": "unauthorized", "error": "invalid token"})
		return false
	}
	return true
}

func (s *Server) handleBackup(w http.ResponseWriter, r *http.Request) {
	filename, data, err := buildBackupArchive()
	if err != nil {
		logf("ERROR", "backup failed: %v", err)
		writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "code": "backup_failed", "error": err.Error()})
		return
	}
	w.Header().Set("Content-Type", "application/gzip")
	w.Header().Set("Content-Disposition", fmt.Sprintf(`attachment; filename="%s"`, filename))
	w.Header().Set("X-Backup-Filename", filename)
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(data)
	logf("INFO", "backup generated: %s (%d bytes) for %s", filename, len(data), r.RemoteAddr)
}

func (s *Server) handleAction(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, 64<<10)
	var req ActionRequest
	dec := json.NewDecoder(r.Body)
	dec.UseNumber()
	if err := dec.Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "code": "bad_request", "error": "请求体不是合法 JSON: " + err.Error()})
		return
	}
	if strings.TrimSpace(req.Action) == "" {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "code": "bad_request", "error": "缺少 action"})
		return
	}
	start := time.Now()
	result, err := executeAction(s.cfg, req)
	took := time.Since(start).Milliseconds()
	rec := actionAudit{
		Time:   time.Now().Format(time.RFC3339),
		Action: req.Action,
		Params: redactParams(req.Params),
		DryRun: req.DryRun,
		OK:     err == nil,
		TookMs: took,
		Remote: r.RemoteAddr,
	}
	if err != nil {
		status := http.StatusInternalServerError
		code := "action_failed"
		msg := err.Error()
		if he, ok := err.(*HTTPError); ok {
			status = he.Status
			code = he.Code
			msg = he.Message
		}
		rec.Error = msg
		appendActionAudit(rec)
		logf("WARN", "action %s failed (%dms): %s", req.Action, took, msg)
		writeJSON(w, status, map[string]any{"ok": false, "code": code, "error": msg})
		return
	}
	appendActionAudit(rec)
	logf("INFO", "action %s ok (%dms) dry_run=%v", req.Action, took, req.DryRun)
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":      true,
		"action":  req.Action,
		"result":  result,
		"took_ms": took,
	})
}
