package logfunnel

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/objstore"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/klauspost/compress/zstd"
	"github.com/nats-io/nats.go/jetstream"
)

type captureReceiptPub struct {
	mu       sync.Mutex
	subjects []string
	msgIDs   []string
	envelopes []*agentv2.Envelope
	failErr  error
}

func (c *captureReceiptPub) PublishEventEnvelope(_ context.Context, subject, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.failErr != nil {
		return nil, c.failErr
	}
	c.subjects = append(c.subjects, subject)
	c.msgIDs = append(c.msgIDs, msgID)
	c.envelopes = append(c.envelopes, env)
	return &jetstream.PubAck{Stream: "STP_EVENTS", Sequence: uint64(len(c.envelopes))}, nil
}

func TestArchiveDirTarZstdDeterministicSkipsSymlinksAndEnforcesMaxBytes(t *testing.T) {
	src := t.TempDir()
	if err := os.WriteFile(filepath.Join(src, "ZZ_INTERNAL"), []byte("Java (JE),test"), 0o600); err != nil {
		t.Fatal(err)
	}
	sub := filepath.Join(src, "nested")
	if err := os.MkdirAll(sub, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sub, "trace.txt"), bytes.Repeat([]byte("stackframe\n"), 200), 0o600); err != nil {
		t.Fatal(err)
	}
	// Hostile symlink inside event dir MUST be skipped (never exfiltrate host files).
	_ = os.Symlink("/etc/passwd", filepath.Join(src, "leak_link"))

	dst := filepath.Join(t.TempDir(), "rep.tar.zst")
	res, err := ArchiveDirTarZstd(context.Background(), src, dst, 10*1024*1024)
	if err != nil {
		t.Fatalf("ArchiveDirTarZstd: %v", err)
	}
	if !res.ZstdVerified || res.FileCount != 2 || res.SizeBytes == 0 || len(res.SHA256Hex) != 64 {
		t.Fatalf("unexpected ArchiveResult: %+v", res)
	}

	// Decompress and verify exact contents and absence of symlink target.
	raw, err := os.ReadFile(dst)
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(raw)
	if hex.EncodeToString(sum[:]) != res.SHA256Hex {
		t.Fatalf("SHA256 mismatch: archive=%s actual=%s", res.SHA256Hex, hex.EncodeToString(sum[:]))
	}
	zr, err := zstd.NewReader(bytes.NewReader(raw))
	if err != nil {
		t.Fatal(err)
	}
	defer zr.Close()
	tr := tar.NewReader(zr)
	gotFiles := map[string]string{}
	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		b, err := io.ReadAll(tr)
		if err != nil {
			t.Fatal(err)
		}
		gotFiles[hdr.Name] = string(b)
	}
	if _, leaked := gotFiles["leak_link"]; leaked {
		t.Fatalf("symlink leak_link was included in tar.zst archive!")
	}
	if gotFiles["ZZ_INTERNAL"] != "Java (JE),test" || !strings.Contains(gotFiles["nested/trace.txt"], "stackframe") {
		t.Fatalf("unexpected extracted files: %v", gotFiles)
	}

	// MaxBytes ceiling MUST fail closed with ErrArchiveTooLarge.
	tinyDst := filepath.Join(t.TempDir(), "tiny.tar.zst")
	if _, err := ArchiveDirTarZstd(context.Background(), src, tinyDst, 16); !errors.Is(err, ErrArchiveTooLarge) {
		t.Fatalf("expected ErrArchiveTooLarge for maxBytes=16, got %v", err)
	}

	// N2: Empty directory (0 regular files) MUST fail closed with ErrEmptyArchive.
	emptyDir := t.TempDir()
	emptyDst := filepath.Join(t.TempDir(), "empty.tar.zst")
	if _, err := ArchiveDirTarZstd(context.Background(), emptyDir, emptyDst, 1024*1024); !errors.Is(err, ErrEmptyArchive) {
		t.Fatalf("N2 regression: expected ErrEmptyArchive for 0-file directory, got %v", err)
	}
}

func TestRepresentativeUploaderHappyPathAndFailoverReceipts(t *testing.T) {
	spool, err := OpenSpool(filepath.Join(t.TempDir(), "spool"), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	occKey := ComputeOccurrenceKey(agentv2.DevicePlatform_DEVICE_PLATFORM_MTK, "MTK-01", "/data/aee_exp/db.01.JE", "2026-12-17 10:00:01", "Java (JE)")
	occDir, err := spool.OccurrenceDir(9001, occKey)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(occDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(occDir, "ZZ_INTERNAL"), []byte("Java (JE),0,0,0,0,0,0,com.app"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := spool.Register(SpoolEntry{
		OccurrenceKey: occKey, JobID: 9001, EventDirName: "db.01.JE", LocalDir: occDir,
	}); err != nil {
		t.Fatal(err)
	}

	var putMu sync.Mutex
	var receivedBody []byte
	var leakedSecretHeader bool
	var statusCode = http.StatusOK

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Agent-Secret") != "" || r.Header.Get("Authorization") != "" {
			putMu.Lock()
			leakedSecretHeader = true
			putMu.Unlock()
		}
		putMu.Lock()
		code := statusCode
		putMu.Unlock()
		if code != http.StatusOK {
			w.WriteHeader(code)
			_, _ = w.Write([]byte("simulated s3 failure"))
			return
		}
		b, _ := io.ReadAll(r.Body)
		putMu.Lock()
		receivedBody = b
		putMu.Unlock()
		w.Header().Set("ETag", `"etag-rep-1"`)
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	objClient, err := objstore.NewClient(objstore.Config{
		AgentSecret: "super-secret-must-never-go-to-s3",
		HostID:      "host-u1",
		TempDir:     t.TempDir(),
	})
	if err != nil {
		t.Fatal(err)
	}
	pub := &captureReceiptPub{}
	uploader, err := NewRepresentativeUploader(UploaderConfig{
		HostID:  "host-u1",
		TempDir: t.TempDir(),
		Spool:   spool,
		Putter:  objClient,
		Pub:     pub,
	})
	if err != nil {
		t.Fatal(err)
	}

	// 1. Happy path: presigned PUT succeeds, zero secret headers, SHA256 matches, spool marked verified.
	grant := &agentv2.RepresentativeUploadGrant{
		GrantId:           "grant-ok-1",
		OccurrenceKey:     occKey,
		IssueSignature:    "mtk|JE|com.app",
		HostId:            "host-u1",
		DeviceSerial:      "MTK-01",
		Bucket:            "stp-evidence",
		ObjectKey:         "runs/100/mtk/BUILD1/db.01.JE.tar.zst",
		PresignedPutUrl:   srv.URL + "/stp-evidence/runs/100/mtk/BUILD1/db.01.JE.tar.zst?X-Amz-Signature=demo",
		ExpiresAtUnixMs:   time.Now().Add(5 * time.Minute).UnixMilli(),
		MaxBytes:          10 * 1024 * 1024,
		ExecutionEpoch:    1,
		LeaseFencingToken: 77,
	}
	receipt, pubErr := uploader.HandleGrant(context.Background(), grant)
	if pubErr != nil {
		t.Fatalf("HandleGrant pubErr: %v", pubErr)
	}
	if receipt.GetErrorMessage() != "" || !receipt.GetZstdVerified() || receipt.GetSizeBytes() == 0 {
		t.Fatalf("unexpected success receipt: %+v", receipt)
	}
	putMu.Lock()
	if leakedSecretHeader {
		t.Fatalf("control-plane secret header leaked to presigned object-store URL!")
	}
	gotSum := sha256.Sum256(receivedBody)
	putMu.Unlock()
	if hex.EncodeToString(gotSum[:]) != receipt.GetSha256() {
		t.Fatalf("uploaded SHA256 mismatch: server=%x receipt=%s", gotSum, receipt.GetSha256())
	}
	ent, err := spool.Lookup(occKey)
	if err != nil || !ent.VerifiedRemote || ent.RemoteSHA256 != receipt.GetSha256() {
		t.Fatalf("expected spool entry VerifiedRemote=true, got %+v (err=%v)", ent, err)
	}
	if len(pub.subjects) != 1 || pub.subjects[0] != natsclient.UploadReceiptEventSubject("host-u1") || pub.msgIDs[0] != "upload_receipt:grant-ok-1" {
		t.Fatalf("unexpected published receipt metadata: subj=%v msgIDs=%v", pub.subjects, pub.msgIDs)
	}

	// 2. Expired grant MUST NOT upload and MUST still emit failure receipt so control plane fails over.
	expiredGrant := &agentv2.RepresentativeUploadGrant{
		GrantId:         "grant-exp-2",
		OccurrenceKey:   occKey,
		HostId:          "host-u1",
		ObjectKey:       "runs/100/mtk/BUILD1/exp.tar.zst",
		PresignedPutUrl: srv.URL + "/expired",
		ExpiresAtUnixMs: time.Now().Add(-1 * time.Minute).UnixMilli(),
	}
	expRec, pubErr := uploader.HandleGrant(context.Background(), expiredGrant)
	if pubErr != nil || !strings.Contains(expRec.GetErrorMessage(), "grant_expired") || expRec.GetZstdVerified() {
		t.Fatalf("expected grant_expired failure receipt, got rec=%+v pubErr=%v", expRec, pubErr)
	}

	// 3. Object-store HTTP 500 MUST emit failure receipt with error_message (enabling candidate failover).
	putMu.Lock()
	statusCode = http.StatusInternalServerError
	putMu.Unlock()
	failGrant := &agentv2.RepresentativeUploadGrant{
		GrantId:         "grant-500-3",
		OccurrenceKey:   occKey,
		HostId:          "host-u1",
		ObjectKey:       "runs/100/mtk/BUILD1/fail.tar.zst",
		PresignedPutUrl: srv.URL + "/fail500",
		ExpiresAtUnixMs: time.Now().Add(5 * time.Minute).UnixMilli(),
	}
	failRec, pubErr := uploader.HandleGrant(context.Background(), failGrant)
	if pubErr != nil || !strings.Contains(failRec.GetErrorMessage(), "presigned_put_failed") || failRec.GetZstdVerified() {
		t.Fatalf("expected presigned_put_failed receipt, got rec=%+v pubErr=%v", failRec, pubErr)
	}
	if len(pub.envelopes) != 3 {
		t.Fatalf("expected 3 published receipts (1 ok + 2 failures), got %d", len(pub.envelopes))
	}
}
