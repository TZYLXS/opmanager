//go:build !linux

package main

func diskUsage(mount string) StorageInfo {
	return StorageInfo{Mount: mount}
}
