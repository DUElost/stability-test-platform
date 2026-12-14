package natsclient

import (
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"errors"
	"fmt"
	"net/url"
	"os"
	"strings"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nkeys"
)

// AuthConfig holds per-host V2 NATS authentication & TLS credentials (ADR-0075 D5).
// Supports per-host Ed25519 NKey, mTLS client certificates, NATS .creds files,
// or token/userpass fallback for local rehearsal.
type AuthConfig struct {
	// Per-host Ed25519 NKey (file path takes precedence if both are empty/set cleanly;
	// setting both NKeySeedFile and NKeySeed simultaneously is rejected to avoid ambiguity).
	NKeySeedFile string
	NKeySeed     string

	// NATS JWT + NKey .creds file.
	CredsFile string

	// Mutual TLS (client certificate + private key + optional custom root CA PEM).
	TLSCertFile   string
	TLSKeyFile    string
	TLSCAFile     string
	TLSServerName string

	// Dev / rehearsal fallback credentials (never logged).
	Token    string
	Username string
	Password string
}

// RedactURL removes embedded userinfo and query parameters from single or
// comma-separated multi-server NATS URLs before logging so credentials never
// appear in logs.
func RedactURL(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return "<invalid-nats-url>"
	}
	parts := strings.Split(trimmed, ",")
	redacted := make([]string, 0, len(parts))
	for _, part := range parts {
		u, err := url.Parse(strings.TrimSpace(part))
		if err != nil || u.Scheme == "" || u.Host == "" {
			return "<invalid-nats-url>"
		}
		if u.User != nil {
			u.User = url.User("***")
		}
		if u.RawQuery != "" {
			u.RawQuery = "redacted=1"
		}
		redacted = append(redacted, u.String())
	}
	return strings.Join(redacted, ",")
}

// BuildTLSConfig constructs a TLS 1.2+ config when any TLS file is configured.
// Returns (nil, nil) if no TLS options are specified.
func (a AuthConfig) BuildTLSConfig() (*tls.Config, error) {
	hasCert := strings.TrimSpace(a.TLSCertFile) != ""
	hasKey := strings.TrimSpace(a.TLSKeyFile) != ""
	hasCA := strings.TrimSpace(a.TLSCAFile) != ""
	if !hasCert && !hasKey && !hasCA && strings.TrimSpace(a.TLSServerName) == "" {
		return nil, nil
	}
	if hasCert != hasKey {
		return nil, errors.New("natsclient: TLSCertFile and TLSKeyFile must be configured together")
	}

	tlsCfg := &tls.Config{
		MinVersion: tls.VersionTLS12,
		ServerName: strings.TrimSpace(a.TLSServerName),
	}
	if hasCert {
		cert, err := tls.LoadX509KeyPair(a.TLSCertFile, a.TLSKeyFile)
		if err != nil {
			return nil, fmt.Errorf("natsclient: load mTLS client keypair: %w", err)
		}
		tlsCfg.Certificates = []tls.Certificate{cert}
	}
	if hasCA {
		pemBytes, err := os.ReadFile(a.TLSCAFile)
		if err != nil {
			return nil, fmt.Errorf("natsclient: read TLS CA file: %w", err)
		}
		pool := x509.NewCertPool()
		if !pool.AppendCertsFromPEM(pemBytes) {
			return nil, errors.New("natsclient: TLS CA file contains no valid PEM certificates")
		}
		tlsCfg.RootCAs = pool
	}
	return tlsCfg, nil
}

// BuildOptions converts AuthConfig into validated nats.Option slices.
func (a AuthConfig) BuildOptions() ([]nats.Option, error) {
	var opts []nats.Option

	tlsCfg, err := a.BuildTLSConfig()
	if err != nil {
		return nil, err
	}
	if tlsCfg != nil {
		opts = append(opts, nats.Secure(tlsCfg))
	}

	seedFile := strings.TrimSpace(a.NKeySeedFile)
	seedInline := strings.TrimSpace(a.NKeySeed)
	if seedFile != "" && seedInline != "" {
		return nil, errors.New("natsclient: specify only one of NKeySeedFile or NKeySeed")
	}
	if seedFile != "" || seedInline != "" {
		kp, err := loadNKeyPair(seedFile, seedInline)
		if err != nil {
			return nil, err
		}
		pub, err := kp.PublicKey()
		if err != nil {
			return nil, fmt.Errorf("natsclient: derive NKey public key: %w", err)
		}
		opts = append(opts, nats.Nkey(pub, func(nonce []byte) ([]byte, error) {
			return kp.Sign(nonce)
		}))
	}

	if creds := strings.TrimSpace(a.CredsFile); creds != "" {
		opts = append(opts, nats.UserCredentials(creds))
	}
	if tok := strings.TrimSpace(a.Token); tok != "" {
		opts = append(opts, nats.Token(tok))
	}
	if user := strings.TrimSpace(a.Username); user != "" {
		opts = append(opts, nats.UserInfo(user, a.Password))
	}
	return opts, nil
}

// AuthKeyFingerprint computes a deterministic SHA-256 hex fingerprint of the
// host's Ed25519 NKey public key or mTLS client certificate leaf DER, suitable
// for HostRegisterRequest.AuthKeyFingerprint (ADR-0075 D5). Returns "" when
// only shared token/anonymous auth is used.
func (a AuthConfig) AuthKeyFingerprint() (string, error) {
	seedFile := strings.TrimSpace(a.NKeySeedFile)
	seedInline := strings.TrimSpace(a.NKeySeed)
	if seedFile != "" || seedInline != "" {
		if seedFile != "" && seedInline != "" {
			return "", errors.New("natsclient: specify only one of NKeySeedFile or NKeySeed")
		}
		kp, err := loadNKeyPair(seedFile, seedInline)
		if err != nil {
			return "", err
		}
		pub, err := kp.PublicKey()
		if err != nil {
			return "", fmt.Errorf("natsclient: derive NKey public key: %w", err)
		}
		sum := sha256.Sum256([]byte("nkey:" + pub))
		return hex.EncodeToString(sum[:]), nil
	}
	if creds := strings.TrimSpace(a.CredsFile); creds != "" {
		raw, err := os.ReadFile(creds)
		if err != nil {
			return "", fmt.Errorf("natsclient: read creds file for fingerprint: %w", err)
		}
		kp, err := nkeys.ParseDecoratedNKey(raw)
		if err != nil {
			return "", fmt.Errorf("natsclient: parse NKey from creds file: %w", err)
		}
		pub, err := kp.PublicKey()
		if err != nil {
			return "", fmt.Errorf("natsclient: derive public key from creds file: %w", err)
		}
		sum := sha256.Sum256([]byte("nkey:" + pub))
		return hex.EncodeToString(sum[:]), nil
	}
	hasCert := strings.TrimSpace(a.TLSCertFile) != ""
	hasKey := strings.TrimSpace(a.TLSKeyFile) != ""
	if hasCert != hasKey {
		return "", errors.New("natsclient: TLSCertFile and TLSKeyFile must be configured together")
	}
	if hasCert {
		cert, err := tls.LoadX509KeyPair(a.TLSCertFile, a.TLSKeyFile)
		if err != nil {
			return "", fmt.Errorf("natsclient: load mTLS cert for fingerprint: %w", err)
		}
		if len(cert.Certificate) == 0 {
			return "", errors.New("natsclient: mTLS certificate chain is empty")
		}
		sum := sha256.Sum256(cert.Certificate[0])
		return hex.EncodeToString(sum[:]), nil
	}
	return "", nil
}

func loadNKeyPair(seedFile, seedInline string) (nkeys.KeyPair, error) {
	var raw []byte
	if seedFile != "" {
		b, err := os.ReadFile(seedFile)
		if err != nil {
			return nil, fmt.Errorf("natsclient: read NKey seed file: %w", err)
		}
		raw = []byte(strings.TrimSpace(string(b)))
	} else {
		raw = []byte(strings.TrimSpace(seedInline))
	}
	kp, err := nkeys.FromSeed(raw)
	if err != nil {
		return nil, fmt.Errorf("natsclient: parse Ed25519 NKey seed: %w", err)
	}
	return kp, nil
}
