package main

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestClearDataDirRemovesStaleStateAndRecreates(t *testing.T) {
	dir := t.TempDir()
	stale := filepath.Join(dir, "agent-data.json")
	if err := os.WriteFile(stale, []byte("stale"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dir, "nested"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := clearDataDir(dir); err != nil {
		t.Fatal(err)
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 0 {
		t.Fatalf("expected an empty data dir, got %d entries", len(entries))
	}
	info, err := os.Stat(dir)
	if err != nil || !info.IsDir() {
		t.Fatalf("data dir was not recreated: %v", err)
	}
}


func TestClearDataDirCreatesAMissingDirectory(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "data")
	if err := clearDataDir(dir); err != nil {
		t.Fatal(err)
	}
	if info, err := os.Stat(dir); err != nil || !info.IsDir() {
		t.Fatalf("expected data dir to be created: %v", err)
	}
}


func TestWaitForFileSeesAFileThatAppears(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "bundle.crt")
	go func() {
		time.Sleep(150 * time.Millisecond)
		_ = os.WriteFile(path, []byte("pem"), 0o600)
	}()
	if !waitForFile(path, 2*time.Second) {
		t.Fatal("expected waitForFile to see the file")
	}
}

func TestWaitForFileTimesOut(t *testing.T) {
	if waitForFile(filepath.Join(t.TempDir(), "absent"), 50*time.Millisecond) {
		t.Fatal("expected waitForFile to time out")
	}
}
