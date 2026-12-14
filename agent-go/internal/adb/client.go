package adb

import (
	"context"
	"errors"
	"fmt"
	"net"
	"sort"
	"strconv"
	"strings"
	"time"
)

// DeviceState represents the ADB connection state reported by adb server.
type DeviceState string

const (
	StateDevice        DeviceState = "device"
	StateOffline       DeviceState = "offline"
	StateUnauthorized  DeviceState = "unauthorized"
	StateAuthorizing   DeviceState = "authorizing"
	StateBootloader    DeviceState = "bootloader"
	StateRecovery      DeviceState = "recovery"
	StateSideload      DeviceState = "sideload"
	StateNoPermissions DeviceState = "no permissions"
	StateUnknown       DeviceState = "unknown"
)

// DeviceInfo describes one ADB-visible device transport.
type DeviceInfo struct {
	Serial      string
	State       DeviceState
	USB         string
	Product     string
	Model       string
	Device      string
	TransportID string
}

// DeviceStateChange records a state transition for an already-visible serial.
type DeviceStateChange struct {
	Serial   string
	Previous DeviceState
	Current  DeviceState
	Device   DeviceInfo
}

// TrackEvent is emitted by Client.TrackDevices on every server push frame or
// transport disconnect.
type TrackEvent struct {
	Snapshot   []DeviceInfo
	Added      []DeviceInfo
	Removed    []DeviceInfo
	Changed    []DeviceStateChange
	Connected  bool
	Err        error
	ObservedAt time.Time
}

// TrackOptions configures Client.TrackDevices reconnect behavior.
type TrackOptions struct {
	InitialBackoff time.Duration
	MaxBackoff     time.Duration
	// BufferSize sets the outgoing channel buffer size (default 16).
	BufferSize int
}

// Client talks natively to a local ADB server over TCP (127.0.0.1:5037).
type Client struct {
	Addr        string
	DialTimeout time.Duration
	ADBBinary   string
}

// NewClient constructs a Client using ResolveServerAddr(addr).
func NewClient(addr string) (*Client, error) {
	resolved, err := ResolveServerAddr(addr)
	if err != nil {
		return nil, err
	}
	return &Client{
		Addr:        resolved,
		DialTimeout: DefaultDialTimeout,
		ADBBinary:   "adb",
	}, nil
}

func (c *Client) dial(ctx context.Context) (net.Conn, error) {
	timeout := c.DialTimeout
	if timeout <= 0 {
		timeout = DefaultDialTimeout
	}
	d := net.Dialer{Timeout: timeout}
	conn, err := d.DialContext(ctx, "tcp", c.Addr)
	if err != nil {
		return nil, wrapIOError(ctx, err)
	}
	return conn, nil
}

// HostVersion queries `host:version` and returns the ADB server protocol version number.
func (c *Client) HostVersion(ctx context.Context) (int, error) {
	conn, err := c.dial(ctx)
	if err != nil {
		return 0, err
	}
	defer conn.Close()
	defer bindContext(ctx, conn)()

	if err := sendService(ctx, conn, "host:version"); err != nil {
		return 0, err
	}
	raw, err := readLengthPrefixed(conn, 64)
	if err != nil {
		return 0, wrapIOError(ctx, err)
	}
	v, err := strconv.ParseInt(strings.TrimSpace(string(raw)), 16, 32)
	if err != nil {
		return 0, &ProtocolError{Service: "host:version", Message: fmt.Sprintf("invalid version hex %q", string(raw))}
	}
	return int(v), nil
}

// ListDevices queries `host:devices-l` and returns a deterministically sorted slice of devices.
func (c *Client) ListDevices(ctx context.Context) ([]DeviceInfo, error) {
	conn, err := c.dial(ctx)
	if err != nil {
		return nil, err
	}
	defer conn.Close()
	defer bindContext(ctx, conn)()

	if err := sendService(ctx, conn, "host:devices-l"); err != nil {
		return nil, err
	}
	raw, err := readLengthPrefixed(conn, 4*1024*1024)
	if err != nil {
		return nil, wrapIOError(ctx, err)
	}
	return ParseDevicesPayload(string(raw)), nil
}

// ParseDevicesPayload parses both `host:devices` / `host:track-devices` and
// `host:devices-l` / `host:track-devices-l` line formats.
func ParseDevicesPayload(payload string) []DeviceInfo {
	lines := strings.Split(payload, "\n")
	out := make([]DeviceInfo, 0, len(lines))
	for _, rawLine := range lines {
		line := strings.TrimSpace(rawLine)
		if line == "" {
			continue
		}
		info, ok := parseDeviceLine(line)
		if !ok {
			continue
		}
		out = append(out, info)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Serial != out[j].Serial {
			return out[i].Serial < out[j].Serial
		}
		if out[i].TransportID != out[j].TransportID {
			return out[i].TransportID < out[j].TransportID
		}
		return out[i].USB < out[j].USB
	})
	return out
}

func parseDeviceLine(line string) (DeviceInfo, bool) {
	// Format examples:
	//   "SER001\tdevice"
	//   "SER001                 device usb:1-2.3 product:foo model:bar device:baz transport_id:7"
	//   "SER002                 no permissions (user in plugdev group); see [...] usb:1-4 transport_id:8"
	fields := strings.Fields(line)
	if len(fields) < 2 {
		return DeviceInfo{}, false
	}
	info := DeviceInfo{Serial: fields[0]}
	restStart := 2
	if fields[1] == "no" && len(fields) >= 3 && fields[2] == "permissions" {
		info.State = StateNoPermissions
		restStart = 3
	} else {
		info.State = DeviceState(fields[1])
	}

	for _, tok := range fields[restStart:] {
		k, v, ok := strings.Cut(tok, ":")
		if !ok {
			continue
		}
		switch k {
		case "usb":
			info.USB = v
		case "product":
			info.Product = v
		case "model":
			info.Model = v
		case "device":
			info.Device = v
		case "transport_id":
			info.TransportID = v
		}
	}
	return info, true
}

// TrackDevices subscribes to `host:track-devices-l` (automatically falling back
// to `host:track-devices` on older adb servers) and streams change snapshots
// until ctx is cancelled. It reconnects automatically on adb server restarts.
func (c *Client) TrackDevices(ctx context.Context, opts TrackOptions) <-chan TrackEvent {
	initialBackoff := opts.InitialBackoff
	if initialBackoff <= 0 {
		initialBackoff = 200 * time.Millisecond
	}
	maxBackoff := opts.MaxBackoff
	if maxBackoff <= 0 {
		maxBackoff = 5 * time.Second
	}
	bufSize := opts.BufferSize
	if bufSize <= 0 {
		bufSize = 16
	}

	ch := make(chan TrackEvent, bufSize)
	go c.trackLoop(ctx, ch, initialBackoff, maxBackoff)
	return ch
}

func (c *Client) trackLoop(ctx context.Context, ch chan<- TrackEvent, initialBackoff, maxBackoff time.Duration) {
	defer close(ch)

	prev := map[string]DeviceInfo{}
	backoff := initialBackoff

	for {
		if ctx.Err() != nil {
			return
		}

		conn, err := c.openTrackStream(ctx)
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			c.emitTrack(ctx, ch, TrackEvent{
				Snapshot:   mapToSortedSlice(prev),
				Connected:  false,
				Err:        err,
				ObservedAt: time.Now(),
			})
			if !sleepContext(ctx, backoff) {
				return
			}
			backoff = minDuration(backoff*2, maxBackoff)
			continue
		}

		// Connected successfully; read length-prefixed snapshot frames until disconnect/cancel.
		err = c.consumeTrackStream(ctx, conn, ch, &prev, &backoff, initialBackoff)
		_ = conn.Close()

		if ctx.Err() != nil {
			return
		}
		c.emitTrack(ctx, ch, TrackEvent{
			Snapshot:   mapToSortedSlice(prev),
			Connected:  false,
			Err:        err,
			ObservedAt: time.Now(),
		})
		if !sleepContext(ctx, backoff) {
			return
		}
		backoff = minDuration(backoff*2, maxBackoff)
	}
}

func (c *Client) openTrackStream(ctx context.Context) (net.Conn, error) {
	// Prefer host:track-devices-l (rich metadata in one stream); fall back to host:track-devices.
	conn, err := c.dial(ctx)
	if err != nil {
		return nil, err
	}
	unbind := bindContext(ctx, conn)
	err = sendService(ctx, conn, "host:track-devices-l")
	unbind()
	if err == nil {
		return conn, nil
	}
	_ = conn.Close()

	// Only fall back on an explicit protocol FAIL (older adb server without -l variant).
	var protoErr *ProtocolError
	if ctx.Err() != nil || !errors.As(err, &protoErr) {
		return nil, err
	}

	conn2, err2 := c.dial(ctx)
	if err2 != nil {
		return nil, err2
	}
	unbind2 := bindContext(ctx, conn2)
	err2 = sendService(ctx, conn2, "host:track-devices")
	unbind2()
	if err2 != nil {
		_ = conn2.Close()
		return nil, err2
	}
	return conn2, nil
}

func (c *Client) consumeTrackStream(
	ctx context.Context,
	conn net.Conn,
	ch chan<- TrackEvent,
	prev *map[string]DeviceInfo,
	backoff *time.Duration,
	initialBackoff time.Duration,
) error {
	defer bindContext(ctx, conn)()
	for {
		raw, err := readLengthPrefixed(conn, 4*1024*1024)
		if err != nil {
			return wrapIOError(ctx, err)
		}
		*backoff = initialBackoff
		snap := ParseDevicesPayload(string(raw))
		ev := diffDevices(*prev, snap)
		ev.Connected = true
		ev.ObservedAt = time.Now()
		*prev = sliceToMap(snap)
		if !c.emitTrack(ctx, ch, ev) {
			return ctx.Err()
		}
	}
}

func (c *Client) emitTrack(ctx context.Context, ch chan<- TrackEvent, ev TrackEvent) bool {
	select {
	case ch <- ev:
		return true
	case <-ctx.Done():
		return false
	}
}

func diffDevices(prev map[string]DeviceInfo, current []DeviceInfo) TrackEvent {
	curMap := sliceToMap(current)
	ev := TrackEvent{Snapshot: current}
	for key, d := range curMap {
		old, existed := prev[key]
		if !existed {
			ev.Added = append(ev.Added, d)
		} else if old.State != d.State || old.USB != d.USB || old.TransportID != d.TransportID {
			ev.Changed = append(ev.Changed, DeviceStateChange{
				Serial:   d.Serial,
				Previous: old.State,
				Current:  d.State,
				Device:   d,
			})
		}
	}
	for key, old := range prev {
		if _, ok := curMap[key]; !ok {
			ev.Removed = append(ev.Removed, old)
		}
	}
	sortDeviceInfos(ev.Added)
	sortDeviceInfos(ev.Removed)
	sort.Slice(ev.Changed, func(i, j int) bool {
		if ev.Changed[i].Serial != ev.Changed[j].Serial {
			return ev.Changed[i].Serial < ev.Changed[j].Serial
		}
		return ev.Changed[i].Device.TransportID < ev.Changed[j].Device.TransportID
	})
	return ev
}

func sortDeviceInfos(items []DeviceInfo) {
	sort.Slice(items, func(i, j int) bool {
		if items[i].Serial != items[j].Serial {
			return items[i].Serial < items[j].Serial
		}
		if items[i].TransportID != items[j].TransportID {
			return items[i].TransportID < items[j].TransportID
		}
		return items[i].USB < items[j].USB
	})
}

func sliceToMap(items []DeviceInfo) map[string]DeviceInfo {
	counts := make(map[string]int, len(items))
	for _, d := range items {
		counts[d.Serial]++
	}
	m := make(map[string]DeviceInfo, len(items))
	seen := make(map[string]int, len(items))
	for _, d := range items {
		key := d.Serial
		if counts[d.Serial] > 1 {
			// Disambiguate duplicate placeholder serials (#3513) by transport_id / usb / ordinal.
			switch {
			case d.TransportID != "":
				key = d.Serial + "\x00tid:" + d.TransportID
			case d.USB != "":
				key = d.Serial + "\x00usb:" + d.USB
			default:
				idx := seen[d.Serial]
				seen[d.Serial] = idx + 1
				key = fmt.Sprintf("%s\x00idx:%d", d.Serial, idx)
			}
		}
		m[key] = d
	}
	return m
}

func mapToSortedSlice(m map[string]DeviceInfo) []DeviceInfo {
	out := make([]DeviceInfo, 0, len(m))
	for _, d := range m {
		out = append(out, d)
	}
	sortDeviceInfos(out)
	return out
}

func sleepContext(ctx context.Context, d time.Duration) bool {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}

func minDuration(a, b time.Duration) time.Duration {
	if a < b {
		return a
	}
	return b
}
