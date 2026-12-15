//go:build linux

package main

import "syscall"

func diskUsage(mount string) StorageInfo {
	var st syscall.Statfs_t
	if err := syscall.Statfs(mount, &st); err != nil {
		return StorageInfo{Mount: mount}
	}
	bsize := uint64(st.Bsize)
	total := st.Blocks * bsize
	free := st.Bfree * bsize
	avail := st.Bavail * bsize
	used := total - free
	pct := 0.0
	if used+avail > 0 {
		pct = float64(used) / float64(used+avail) * 100
	}
	return StorageInfo{
		Mount:     mount,
		Total:     int64(total),
		Used:      int64(used),
		Available: int64(avail),
		UsagePct:  round1(pct),
	}
}
