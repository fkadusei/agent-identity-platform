// agent-probe is the SPIRE agent liveness/readiness check (S43).
//
// `spire-agent healthcheck` answers whether the Workload API socket is served;
// it can keep saying "healthy" while the agent holds a cached SVID that is
// expired or signed by a CA the current trust bundle no longer contains (the
// 2026-11-19 stale-state outage). This probe reads the agent's cached SVID and
// verifies it against the mounted trust bundle and the clock:
//
//   - the Workload API socket exists;
//   - agent-data.json has an SVID;
//   - it is not expired (with a small safety margin);
//   - it chains to the current /run/spire/bundle/bundle.crt.
//
// A failure makes the kubelet restart the container; agent-entrypoint clears
// the data directory, so the agent re-attests cleanly.
package main

import (
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"flag"
	"fmt"
	"os"
	"time"
)

type agentData struct {
	SVID         [][]byte `json:"svid"`
	Bundle       [][]byte `json:"bundle"`
	Reattestable bool     `json:"reattestable"`
}

func check(dataPath, bundlePath, socketPath string, now time.Time, minRemaining time.Duration) error {
	if _, err := os.Stat(socketPath); err != nil {
		return fmt.Errorf("workload API socket missing (%s): %w", socketPath, err)
	}
	raw, err := os.ReadFile(dataPath)
	if err != nil {
		return fmt.Errorf("no cached agent data (%s): %w", dataPath, err)
	}
	var data agentData
	if err := json.Unmarshal(raw, &data); err != nil {
		return fmt.Errorf("unreadable agent data: %w", err)
	}
	if len(data.SVID) == 0 {
		return errors.New("agent has no cached SVID (not attested)")
	}
	certs := make([]*x509.Certificate, 0, len(data.SVID))
	for _, der := range data.SVID {
		block, _ := pem.Decode(der)
		if block == nil {
			return errors.New("cached SVID contains an unreadable PEM block")
		}
		cert, err := x509.ParseCertificate(block.Bytes)
		if err != nil {
			return fmt.Errorf("cached SVID certificate is invalid: %w", err)
		}
		certs = append(certs, cert)
	}
	leaf := certs[0]
	for _, c := range certs {
		if !c.IsCA {
			leaf = c
			break
		}
	}
	if !now.Before(leaf.NotAfter) {
		return fmt.Errorf("cached agent SVID expired at %s", leaf.NotAfter.UTC().Format(time.RFC3339))
	}
	if leaf.NotAfter.Sub(now) < minRemaining {
		return fmt.Errorf(
			"cached agent SVID expires too soon (%s remaining)",
			leaf.NotAfter.Sub(now).Round(time.Second),
		)
	}
	bundlePEM, err := os.ReadFile(bundlePath)
	if err != nil {
		return fmt.Errorf("cannot read trust bundle (%s): %w", bundlePath, err)
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(bundlePEM) {
		return fmt.Errorf("trust bundle (%s) has no certificates", bundlePath)
	}
	intermediates := x509.NewCertPool()
	for _, c := range certs {
		if c != leaf {
			intermediates.AddCert(c)
		}
	}
	if _, err := leaf.Verify(x509.VerifyOptions{
		Roots:         roots,
		Intermediates: intermediates,
		CurrentTime:   now,
		KeyUsages:     []x509.ExtKeyUsage{x509.ExtKeyUsageAny},
	}); err != nil {
		return fmt.Errorf("cached agent SVID does not chain to the current trust bundle: %w", err)
	}
	return nil
}

func main() {
	dataPath := flag.String("data", "/run/spire/data/agent-data.json", "the agent's cached SVID file")
	bundlePath := flag.String("bundle", "/run/spire/bundle/bundle.crt", "the current trust bundle")
	socketPath := flag.String("socket", "/run/spire/sockets/agent.sock", "the Workload API socket")
	minRemaining := flag.Duration("min-remaining", time.Minute, "minimum SVID lifetime left")
	flag.Parse()
	if err := check(*dataPath, *bundlePath, *socketPath, time.Now(), *minRemaining); err != nil {
		fmt.Fprintln(os.Stderr, "agent-probe:", err)
		os.Exit(1)
	}
}
