package main

import (
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"sync"
	"time"
)

var (
	logMu        sync.Mutex
	auditMu      sync.Mutex
	maxLogSize   int64 = 256 * 1024
	maxAuditSize int64 = 128 * 1024
)

func appendLogLine(line string) {
	logMu.Lock()
	defer logMu.Unlock()
	if st, err := os.Stat(logFilePath); err == nil && st.Size() > maxLogSize {
		_ = os.Rename(logFilePath, logFilePath+".1")
	}
	f, err := os.OpenFile(logFilePath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0644)
	if err != nil {
		return
	}
	defer f.Close()
	_, _ = f.WriteString(line + "\n")
}

func logf(level, format string, args ...any) {
	msg := fmt.Sprintf(format, args...)
	line := fmt.Sprintf("%s [%s] %s", time.Now().Format(time.RFC3339), level, msg)
	fmt.Println(line)
	appendLogLine(line)
}

type actionAudit struct {
	Time   string         `json:"time"`
	Action string         `json:"action"`
	Params map[string]any `json:"params,omitempty"`
	DryRun bool           `json:"dry_run,omitempty"`
	OK     bool           `json:"ok"`
	Error  string         `json:"error,omitempty"`
	TookMs int64          `json:"took_ms"`
	Remote string         `json:"remote,omitempty"`
}

func redactParams(params map[string]any) map[string]any {
	if len(params) == 0 {
		return nil
	}
	out := make(map[string]any, len(params))
	for k, v := range params {
		lk := strings.ToLower(k)
		if strings.Contains(lk, "key") || strings.Contains(lk, "pass") || strings.Contains(lk, "secret") || strings.Contains(lk, "token") {
			out[k] = "******"
		} else {
			out[k] = v
		}
	}
	return out
}

func appendActionAudit(rec actionAudit) {
	auditMu.Lock()
	defer auditMu.Unlock()
	if st, err := os.Stat(auditFilePath); err == nil && st.Size() > maxAuditSize {
		_ = os.Rename(auditFilePath, auditFilePath+".1")
	}
	b, err := json.Marshal(rec)
	if err != nil {
		return
	}
	f, err := os.OpenFile(auditFilePath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		return
	}
	defer f.Close()
	_, _ = f.Write(append(b, '\n'))
}

func readRecentActions(limit int) []json.RawMessage {
	if limit <= 0 {
		limit = 5
	}
	data, err := os.ReadFile(auditFilePath)
	if err != nil {
		return []json.RawMessage{}
	}
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	out := make([]json.RawMessage, 0, limit)
	start := 0
	if len(lines) > limit {
		start = len(lines) - limit
	}
	for _, l := range lines[start:] {
		l = strings.TrimSpace(l)
		if l == "" {
			continue
		}
		out = append(out, json.RawMessage(l))
	}
	return out
}

func readRecentLogs(limit int) []string {
	if limit <= 0 {
		limit = 100
	}
	data, err := os.ReadFile(logFilePath)
	if err != nil {
		return []string{}
	}
	lines := strings.Split(strings.TrimRight(string(data), "\n"), "\n")
	if len(lines) > limit {
		lines = lines[len(lines)-limit:]
	}
	out := make([]string, 0, len(lines))
	for _, l := range lines {
		if l != "" {
			out = append(out, l)
		}
	}
	return out
}
