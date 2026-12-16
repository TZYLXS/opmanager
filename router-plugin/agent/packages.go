package main

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"
)

type packageItem struct {
	Name        string `json:"name"`
	Version     string `json:"version"`
	Arch        string `json:"arch,omitempty"`
	Description string `json:"description,omitempty"`
}

var reApkPkgVersion = regexp.MustCompile(`^(.+?)-(\d[^\s]*)$`)

func detectPackageManager() string {
	if lookPath("opkg") != "" {
		return "opkg"
	}
	if lookPath("apk") != "" {
		return "apk"
	}
	return ""
}

func splitApkPkgVersion(token string) (string, string) {
	if m := reApkPkgVersion.FindStringSubmatch(token); m != nil {
		return m[1], m[2]
	}
	return token, ""
}

func listInstalledPackages() (string, []packageItem, error) {
	manager := detectPackageManager()
	out := make([]packageItem, 0)
	switch manager {
	case "opkg":
		raw, errOut, err := runCommand(10*time.Second, "opkg", "list-installed")
		if err != nil {
			return manager, nil, fmt.Errorf("读取 opkg 软件包列表失败: %v %s", err, truncate(errOut, 160))
		}
		seen := map[string]bool{}
		for _, line := range strings.Split(raw, "\n") {
			line = strings.TrimSpace(line)
			if line == "" {
				continue
			}
			parts := strings.SplitN(line, " - ", 2)
			name := strings.TrimSpace(parts[0])
			version := ""
			desc := ""
			if len(parts) == 2 {
				version = strings.TrimSpace(parts[1])
			}
			if name == "" || seen[name] {
				continue
			}
			seen[name] = true
			out = append(out, packageItem{Name: name, Version: version, Description: desc})
		}
	case "apk":
		raw, errOut, err := runCommand(10*time.Second, "apk", "list", "--installed")
		if err != nil {
			raw, errOut, err = runCommand(10*time.Second, "apk", "info", "-vv")
		}
		if err != nil {
			return manager, nil, fmt.Errorf("读取 apk 软件包列表失败: %v %s", err, truncate(errOut, 160))
		}
		seen := map[string]bool{}
		for _, line := range strings.Split(raw, "\n") {
			line = strings.TrimSpace(line)
			if line == "" || strings.HasPrefix(line, "WARNING") {
				continue
			}
			fields := strings.Fields(line)
			if len(fields) == 0 {
				continue
			}
			name, version := splitApkPkgVersion(fields[0])
			if name == "" || seen[name] {
				continue
			}
			seen[name] = true
			arch := ""
			desc := ""
			if len(fields) >= 2 && !strings.HasPrefix(fields[1], "-") && !strings.HasPrefix(fields[1], "{") && !strings.HasPrefix(fields[1], "(") {
				arch = fields[1]
			}
			// apk info -vv 格式：name-version - description
			if idx := strings.Index(line, " - "); idx >= 0 {
				desc = strings.TrimSpace(line[idx+3:])
			} else if len(fields) >= 3 {
				desc = strings.Join(fields[2:], " ")
			}
			out = append(out, packageItem{Name: name, Version: version, Arch: arch, Description: truncate(desc, 200)})
		}
	default:
		return "", nil, fmt.Errorf("未在路由器上找到 opkg 或 apk 包管理器")
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return manager, out, nil
}

func sanitizePackageFilename(raw string) (string, string, *HTTPError) {
	name := strings.TrimSpace(raw)
	if name == "" {
		return "", "", httpErr(400, "missing_filename", "缺少安装包文件名（X-Package-Filename）")
	}
	if strings.ContainsAny(name, "/\\\x00\r\n") {
		return "", "", httpErr(400, "invalid_filename", "安装包文件名不能包含路径或换行")
	}
	name = filepath.Base(name)
	ext := strings.ToLower(filepath.Ext(name))
	if ext != ".ipk" && ext != ".apk" && ext != ".opk" {
		return "", "", httpErr(400, "unsupported_package", "仅支持 .ipk / .apk / .opk 安装包")
	}
	if len(name) > 180 {
		return "", "", httpErr(400, "invalid_filename", "安装包文件名过长")
	}
	return name, ext, nil
}

func (s *Server) handlePackages(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "code": "method_not_allowed", "error": "只支持 GET"})
		return
	}
	manager, items, err := listInstalledPackages()
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "code": "list_packages_failed", "error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":       true,
		"manager":  manager,
		"count":    len(items),
		"packages": items,
	})
}

func (s *Server) handlePackageInstall(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "code": "method_not_allowed", "error": "只支持 POST"})
		return
	}
	if !s.cfg.AllowWrite {
		writeJSON(w, http.StatusForbidden, map[string]any{"ok": false, "code": "write_disabled", "error": "插件配置已关闭写操作（allow_write=0）"})
		return
	}
	filenameRaw := r.Header.Get("X-Package-Filename")
	if filenameRaw == "" {
		filenameRaw = r.URL.Query().Get("filename")
	}
	filename, ext, herr := sanitizePackageFilename(filenameRaw)
	if herr != nil {
		writeJSON(w, herr.Status, map[string]any{"ok": false, "code": herr.Code, "error": herr.Message})
		return
	}
	const maxPackageBytes = 32 << 20
	r.Body = http.MaxBytesReader(w, r.Body, maxPackageBytes)
	data, err := io.ReadAll(r.Body)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "code": "read_failed", "error": "读取安装包失败或文件超过 32MB: " + err.Error()})
		return
	}
	if len(data) == 0 {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "code": "empty_package", "error": "安装包内容为空"})
		return
	}
	sum := sha256.Sum256(data)
	digest := hex.EncodeToString(sum[:])

	manager := "opkg"
	if ext == ".apk" {
		manager = "apk"
	}
	bin := lookPath(manager)
	if bin == "" {
		// 按扩展名找不到时，回退到路由器当前可用的包管理器。
		if alt := detectPackageManager(); alt != "" {
			manager = alt
			bin = lookPath(manager)
		}
	}
	if bin == "" {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "code": "no_package_manager", "error": "路由器缺少 " + manager + " 包管理器"})
		return
	}

	remotePath := fmt.Sprintf("/tmp/opmgr-%s-%s", digest[:8], filename)
	if err := os.WriteFile(remotePath, data, 0600); err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "code": "write_failed", "error": "写入临时安装包失败: " + err.Error()})
		return
	}
	defer os.Remove(remotePath)

	start := time.Now()
	var out, errOut string
	var cmdErr error
	if manager == "opkg" {
		out, errOut, cmdErr = runCommand(120*time.Second, bin, "install", "--force-reinstall", "--force-depends", remotePath)
	} else {
		out, errOut, cmdErr = runCommand(120*time.Second, bin, "add", "--allow-untrusted", remotePath)
		if cmdErr != nil {
			out2, err2, err22 := runCommand(120*time.Second, bin, "add", "--allow-untrusted", "--force-reinstall", remotePath)
			out = out + "\n--- fallback ---\n" + out2
			if err22 != nil {
				errOut = errOut + "\n" + err2
			}
			cmdErr = err22
		}
	}
	took := time.Since(start).Milliseconds()
	rec := actionAudit{
		Time:   time.Now().Format(time.RFC3339),
		Action: "install_package",
		Params: redactParams(map[string]any{"filename": filename, "manager": manager, "sha256": digest, "bytes": len(data)}),
		OK:     cmdErr == nil,
		TookMs: took,
		Remote: r.RemoteAddr,
	}
	if cmdErr != nil {
		msg := strings.TrimSpace(firstNonEmpty(errOut, out, cmdErr.Error()))
		rec.Error = truncate(msg, 300)
		appendActionAudit(rec)
		logf("WARN", "install package %s failed (%dms): %s", filename, took, truncate(msg, 200))
		writeJSON(w, http.StatusInternalServerError, map[string]any{
			"ok":      false,
			"code":    "install_failed",
			"error":   "安装包安装失败: " + truncate(msg, 500),
			"output":  truncate(out+"\n"+errOut, 4000),
			"sha256":  digest,
			"manager": manager,
		})
		return
	}
	appendActionAudit(rec)
	logf("INFO", "install package %s ok (%dms) manager=%s", filename, took, manager)
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":        true,
		"installed": true,
		"filename":  filename,
		"manager":   manager,
		"sha256":    digest,
		"bytes":     len(data),
		"output":    truncate(strings.TrimSpace(out+"\n"+errOut), 4000),
		"took_ms":   took,
	})
}
