//go:build !linux

package main

func setBroadcast(fd uintptr) error { return nil }
