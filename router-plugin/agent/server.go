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
			"ok":      true,
			"service": "openwrt-manager-agent",
			"version": Version,
		})
		return
	case "/api/v1/status", "/api/v1/backup", "/api/v1/action", "/api/v1/version", "/api/v1/traffic", "/api/v1/packages", "/api/v1/packages/install", "/api/v1/network":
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
	case "/api/v1/network":
		s.handleNetwork(w, r)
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

func (s *Server) authorize(w http.ResponseWriter, r *http.Request) bool {
	if s.cfg.Token == "" {
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{
			"ok":    false,
			"code":  "token_not_configured",
			"error": "插件尚未配置 token，请在路由器 /etc/config/openwrt_manager 中设置 token",
		})
		return false
	}
	tok := strings.TrimSpace(r.Header.Get("X-Agent-Token"))
	if tok == "" {
		if auth := strings.TrimSpace(r.Header.Get("Authorization")); strings.HasPrefix(strings.ToLower(auth), "bearer ") {
			tok = strings.TrimSpace(auth[7:])
		}
	}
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
