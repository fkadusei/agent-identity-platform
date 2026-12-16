// agent-entrypoint runs as PID 1 in the SPIRE agent container (S43).
//
// It clears the agent's data directory before starting the agent, so a container
// restart (including one triggered by a failed liveness probe) starts from a
// clean slate and re-attests, instead of reusing a stale cached identity after
// the SPIRE server's CA changed. The directory is an emptyDir, so a *pod*
// delete already started clean; this covers the kubelet restarting just the
// container in the same pod.
package main

import (
	"log"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"syscall"
)

const (
	defaultDataDir = "/run/spire/data"
	defaultSocket  = "/run/spire/sockets/agent.sock"
	agentBinary    = "/opt/spire/bin/spire-agent"
)

func envOr(name, fallback string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return fallback
}

// clearDataDir removes every entry inside dir, keeping the directory itself.
// The data dir is a volume mount point, so removing the directory fails with
// "device or resource busy"; only its contents can be removed.
func clearDataDir(dir string) error {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if err := os.RemoveAll(filepath.Join(dir, entry.Name())); err != nil {
			return err
		}
	}
	return nil
}

func main() {
	dataDir := envOr("SPIRE_DATA_DIR", defaultDataDir)
	socket := envOr("SPIRE_SOCKET_PATH", defaultSocket)
	if err := clearDataDir(dataDir); err != nil {
		log.Fatalf("agent-entrypoint: clear %s: %v", dataDir, err)
	}
	// A stale socket from the previous container would make healthchecks lie.
	_ = os.Remove(socket)
	_ = os.MkdirAll(filepath.Dir(socket), 0o755)
	cmd := exec.Command(agentBinary, os.Args[1:]...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	if err := cmd.Start(); err != nil {
		log.Fatalf("agent-entrypoint: start %s: %v", agentBinary, err)
	}
	signals := make(chan os.Signal, 1)
	signal.Notify(signals, syscall.SIGTERM, syscall.SIGINT)
	go func() {
		for sig := range signals {
			if cmd.Process != nil {
				_ = cmd.Process.Signal(sig)
			}
		}
	}()
	if err := cmd.Wait(); err != nil {
		if exitErr, ok := err.(*exec.ExitError); ok {
			os.Exit(exitErr.ExitCode())
		}
		log.Fatalf("agent-entrypoint: wait for %s: %v", agentBinary, err)
	}
}
