package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"math/big"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func writeFixture(t *testing.T, now time.Time, notAfter time.Time, wrongBundle bool) (dataPath, bundlePath, socketPath string) {
	t.Helper()
	dir := t.TempDir()
	caKey, err := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	caTmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "test-ca"},
		NotBefore:             now.Add(-time.Hour),
		NotAfter:              now.Add(24 * time.Hour),
		IsCA:                  true,
		BasicConstraintsValid: true,
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
	}
	caDER, err := x509.CreateCertificate(rand.Reader, caTmpl, caTmpl, &caKey.PublicKey, caKey)
	if err != nil {
		t.Fatal(err)
	}
	caCert, _ := x509.ParseCertificate(caDER)
	leafKey, err := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	leafTmpl := &x509.Certificate{
		SerialNumber: big.NewInt(2),
		Subject:      pkix.Name{CommonName: "agent"},
		NotBefore:    now.Add(-time.Hour),
		NotAfter:     notAfter,
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth},
	}
	leafDER, err := x509.CreateCertificate(rand.Reader, leafTmpl, caCert, &leafKey.PublicKey, caKey)
	if err != nil {
		t.Fatal(err)
	}
	leafPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: leafDER})
	data := agentData{SVID: [][]byte{leafPEM}, Reattestable: true}
	raw, _ := json.Marshal(data)
	dataPath = filepath.Join(dir, "agent-data.json")
	if err := os.WriteFile(dataPath, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	if wrongBundle {
		otherKey, _ := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
		otherTmpl := *caTmpl
		otherTmpl.SerialNumber = big.NewInt(3)
		otherDER, _ := x509.CreateCertificate(rand.Reader, &otherTmpl, &otherTmpl, &otherKey.PublicKey, otherKey)
		caPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: otherDER})
		bundlePath = filepath.Join(dir, "bundle.crt")
		_ = os.WriteFile(bundlePath, caPEM, 0o600)
	} else {
		caPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: caDER})
		bundlePath = filepath.Join(dir, "bundle.crt")
		_ = os.WriteFile(bundlePath, caPEM, 0o600)
	}
	socketPath = filepath.Join(dir, "agent.sock")
	if err := os.WriteFile(socketPath, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	return dataPath, bundlePath, socketPath
}

func TestValidAgentSVIDPasses(t *testing.T) {
	now := time.Now()
	d, b, s := writeFixture(t, now, now.Add(30*time.Minute), false)
	if err := check(d, b, s, now, time.Minute); err != nil {
		t.Fatalf("expected pass, got %v", err)
	}
}

func TestExpiredSVIDFails(t *testing.T) {
	now := time.Now()
	d, b, s := writeFixture(t, now, now.Add(-time.Minute), false)
	if err := check(d, b, s, now, time.Minute); err == nil {
		t.Fatal("expected expired SVID to fail")
	}
}

func TestSVIDExpiringTooSoonFails(t *testing.T) {
	now := time.Now()
	d, b, s := writeFixture(t, now, now.Add(10*time.Second), false)
	if err := check(d, b, s, now, time.Minute); err == nil {
		t.Fatal("expected short-lived SVID to fail")
	}
}

func TestSVIDFromOldCAFailsAgainstNewBundle(t *testing.T) {
	now := time.Now()
	d, b, s := writeFixture(t, now, now.Add(30*time.Minute), true)
	if err := check(d, b, s, now, time.Minute); err == nil {
		t.Fatal("expected SVID signed by an old CA to fail against the new bundle")
	}
}

func TestMissingSocketOrDataFails(t *testing.T) {
	now := time.Now()
	d, b, s := writeFixture(t, now, now.Add(30*time.Minute), false)
	if err := check(d, b, filepath.Join(t.TempDir(), "absent.sock"), now, time.Minute); err == nil {
		t.Fatal("expected missing socket to fail")
	}
	if err := check(filepath.Join(t.TempDir(), "absent.json"), b, s, now, time.Minute); err == nil {
		t.Fatal("expected missing agent data to fail")
	}
}
