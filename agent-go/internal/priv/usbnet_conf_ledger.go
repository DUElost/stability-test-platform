//go:build linux

package priv

import (
	"bytes"
	"crypto/ed25519"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"math/big"
	"net/netip"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"golang.org/x/sys/unix"
)

var (
	ed25519SPKIPrefix = []byte{0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x03, 0x21, 0x00}
	ed25519P          = new(big.Int).Sub(new(big.Int).Lsh(big.NewInt(1), 255), big.NewInt(19))
	ed25519D          = func() *big.Int {
		// d = -121665 * inv(121666) mod p
		inv := new(big.Int).ModInverse(big.NewInt(121666), ed25519P)
		d := new(big.Int).Mul(big.NewInt(-121665), inv)
		return d.Mod(d, ed25519P)
	}()
	ed25519I       = new(big.Int).Exp(big.NewInt(2), new(big.Int).Rsh(new(big.Int).Sub(ed25519P, big.NewInt(1)), 2), ed25519P)
	ed25519P5Over8 = new(big.Int).Rsh(new(big.Int).Sub(ed25519P, big.NewInt(5)), 3)
)

// isValidEd25519Point checks RFC 8032 compressed Edwards25519 point decoding so
// ParseEd25519Pubkey rejects malformed 32-byte keys at config-load time
// (matching Python's _ed25519_point_decode).
func isValidEd25519Point(encoded []byte) bool {
	if len(encoded) != ed25519.PublicKeySize {
		return false
	}
	// Little-endian decode of 255-bit y and 1-bit sign.
	var rev [32]byte
	for i := 0; i < 32; i++ {
		rev[31-i] = encoded[i]
	}
	sign := (rev[0] >> 7) & 1
	rev[0] &= 0x7f
	y := new(big.Int).SetBytes(rev[:])
	if y.Cmp(ed25519P) >= 0 {
		return false
	}
	one := big.NewInt(1)
	y2 := new(big.Int).Mul(y, y)
	y2.Mod(y2, ed25519P)

	u := new(big.Int).Sub(y2, one)
	u.Mod(u, ed25519P)

	v := new(big.Int).Mul(ed25519D, y2)
	v.Add(v, one)
	v.Mod(v, ed25519P)

	v2 := new(big.Int).Mul(v, v)
	v2.Mod(v2, ed25519P)
	v3 := new(big.Int).Mul(v2, v)
	v3.Mod(v3, ed25519P)
	v6 := new(big.Int).Mul(v3, v3)
	v6.Mod(v6, ed25519P)
	v7 := new(big.Int).Mul(v6, v)
	v7.Mod(v7, ed25519P)

	uv7 := new(big.Int).Mul(u, v7)
	uv7.Mod(uv7, ed25519P)
	pow := new(big.Int).Exp(uv7, ed25519P5Over8, ed25519P)

	x := new(big.Int).Mul(u, v3)
	x.Mod(x, ed25519P)
	x.Mul(x, pow)
	x.Mod(x, ed25519P)

	vx2 := new(big.Int).Mul(x, x)
	vx2.Mod(vx2, ed25519P)
	vx2.Mul(vx2, v)
	vx2.Mod(vx2, ed25519P)

	negU := new(big.Int).Neg(u)
	negU.Mod(negU, ed25519P)
	if vx2.Cmp(u) == 0 {
		// ok
	} else if vx2.Cmp(negU) == 0 {
		x.Mul(x, ed25519I)
		x.Mod(x, ed25519P)
	} else {
		return false
	}
	if x.Sign() == 0 && sign == 1 {
		return false
	}
	return true
}

// ParseEd25519Pubkey parses an Ed25519 verify public key from SPKI PEM or raw
// 32-byte base64url/base64 (optionally prefixed with "ed25519:").
func ParseEd25519Pubkey(raw string) (ed25519.PublicKey, error) {
	text := strings.TrimSpace(raw)
	if text == "" {
		return nil, privFail("control_plane_verify_pubkey must be a non-empty string")
	}
	var keyBytes []byte
	if strings.HasPrefix(text, "-----BEGIN PUBLIC KEY-----") {
		rawLines := splitEnvLines(text)
		var lines []string
		for _, ln := range rawLines {
			if s := strings.TrimSpace(ln); s != "" {
				lines = append(lines, s)
			}
		}
		if len(lines) < 3 || lines[0] != "-----BEGIN PUBLIC KEY-----" || lines[len(lines)-1] != "-----END PUBLIC KEY-----" {
			return nil, privFail("control_plane_verify_pubkey has malformed PEM envelope")
		}
		b64Body := strings.Join(lines[1:len(lines)-1], "")
		der, err := base64.StdEncoding.DecodeString(b64Body)
		if err != nil {
			return nil, privFail("control_plane_verify_pubkey PEM base64 invalid: %v", err)
		}
		if len(der) != 44 || !bytes.HasPrefix(der, ed25519SPKIPrefix) {
			return nil, privFail("control_plane_verify_pubkey PEM is not a valid Ed25519 SPKI key")
		}
		keyBytes = append([]byte(nil), der[12:]...)
	} else {
		body := strings.TrimPrefix(text, "ed25519:")
		pad := strings.Repeat("=", (4-len(body)%4)%4)
		for _, enc := range []*base64.Encoding{base64.URLEncoding, base64.StdEncoding} {
			cand, err := enc.DecodeString(body + pad)
			if err == nil && len(cand) == ed25519.PublicKeySize {
				keyBytes = cand
				break
			}
		}
		if keyBytes == nil {
			return nil, privFail("control_plane_verify_pubkey must be Ed25519 SPKI PEM or 32-byte base64url/base64")
		}
	}
	if !isValidEd25519Point(keyBytes) {
		return nil, privFail("control_plane_verify_pubkey is not a valid Ed25519 curve point")
	}
	return ed25519.PublicKey(keyBytes), nil
}

// USBNetProfile holds the validated configuration for one egress ("direct"|"vpn").
type USBNetProfile struct {
	Bridge          string
	SubnetCIDR      string
	PrefixLen       int
	GatewayIP       string
	DHCPStart       string
	DHCPEnd         string
	Netmask         string
	UpstreamDNS     []string
	UplinkIface     string
	LocalDNSForward bool
	VPNGatewayIPs   []string
}

// USBNetConf holds the validated contents of /etc/stp-usbnet.conf.
type USBNetConf struct {
	USBNetEnabled         bool
	HostID                string
	ControlPlaneVerifyKey ed25519.PublicKey
	AllowedUSBPorts       []string
	AllowedEgresses       []string
	EgressProfiles        map[string]*USBNetProfile
	USBNetMaxDevices      int
}

func addrFromU32(v uint32) netip.Addr {
	var b [4]byte
	binary.BigEndian.PutUint32(b[:], v)
	return netip.AddrFrom4(b)
}

var usbnetRFC1918Prefixes = []netip.Prefix{
	netip.MustParsePrefix("10.0.0.0/8"),
	netip.MustParsePrefix("172.16.0.0/12"),
	netip.MustParsePrefix("192.168.0.0/16"),
}

func usbnetIsRFC1918IPv4(addr netip.Addr) bool {
	if !addr.Is4() {
		return false
	}
	for _, prefix := range usbnetRFC1918Prefixes {
		if prefix.Contains(addr) {
			return true
		}
	}
	return false
}

func usbnetIsReservedIPv4(addr netip.Addr) bool {
	if !addr.Is4() {
		return false
	}
	// 240.0.0.0/4 is reserved (IETF protocol assignments + limited broadcast
	// 255.255.255.255), matching Python ipaddress.IPv4Address.is_reserved.
	return addr.As4()[0] >= 240
}

func validateIPv4Unicast(raw any, label string) (string, error) {
	s, ok := raw.(string)
	if !ok || strings.TrimSpace(s) == "" {
		return "", privFail("%s must be a non-empty IPv4 string", label)
	}
	addr, err := netip.ParseAddr(strings.TrimSpace(s))
	if err != nil || !addr.Is4() {
		return "", privFail("%s is not a valid IPv4 address: %v", label, err)
	}
	if addr.IsUnspecified() || addr.IsLoopback() || addr.IsMulticast() ||
		addr.IsLinkLocalUnicast() || addr.IsLinkLocalMulticast() ||
		usbnetIsReservedIPv4(addr) {
		return "", privFail("%s must be a routable IPv4 unicast address, got %s", label, addr.String())
	}
	return addr.String(), nil
}

// validateUSBNetSubnetCIDR enforces strict RFC 1918 egress subnets shared with
// backend/agent/contracts/usb_net.py: /16../29, no host bits, only 10/8,
// 172.16/12 or 192.168/16 (rejecting documentation/benchmarking/240.0.0.0/4/
// limited-broadcast ranges).
func validateUSBNetSubnetCIDR(cidrRaw string) (netip.Prefix, error) {
	cidrRaw = strings.TrimSpace(cidrRaw)
	prefix, err := netip.ParsePrefix(cidrRaw)
	if err != nil || !prefix.Addr().Is4() || prefix != prefix.Masked() {
		return netip.Prefix{}, privFail("invalid IPv4 CIDR: %s", cidrRaw)
	}
	bits := prefix.Bits()
	if bits < 16 || bits > 29 {
		return netip.Prefix{}, privFail("prefixlen must be in 16..29")
	}
	netAddr := prefix.Addr()
	netBytes := netAddr.As4()
	netU32 := binary.BigEndian.Uint32(netBytes[:])
	maskU32 := uint32(0xffffffff) << uint(32-bits)
	bcastAddr := addrFromU32(netU32 | ^maskU32)
	limitedBroadcast := addrFromU32(0xffffffff)
	if !usbnetIsRFC1918IPv4(netAddr) || !usbnetIsRFC1918IPv4(bcastAddr) ||
		netAddr == limitedBroadcast || bcastAddr == limitedBroadcast ||
		netAddr.IsUnspecified() || netAddr.IsLoopback() ||
		netAddr.IsLinkLocalUnicast() || netAddr.IsMulticast() {
		return netip.Prefix{}, privFail("must be an RFC 1918 IPv4 subnet")
	}
	return prefix, nil
}

func validateUSBNetSubnetsDisjoint(subnets map[string]string) error {
	names := make([]string, 0, len(subnets))
	for name := range subnets {
		names = append(names, name)
	}
	sort.Strings(names)
	prefixes := make(map[string]netip.Prefix, len(names))
	for _, name := range names {
		prefix, err := validateUSBNetSubnetCIDR(subnets[name])
		if err != nil {
			return err
		}
		prefixes[name] = prefix
	}
	for i := 0; i < len(names); i++ {
		for j := i + 1; j < len(names); j++ {
			if prefixes[names[i]].Overlaps(prefixes[names[j]]) {
				return privFail(
					"egress_profiles[%s].subnet_cidr %s overlaps egress_profiles[%s].subnet_cidr %s",
					names[i], prefixes[names[i]], names[j], prefixes[names[j]],
				)
			}
		}
	}
	return nil
}

func validateUSBNetProfile(egress string, raw any) (*USBNetProfile, error) {
	profile, ok := raw.(map[string]any)
	if !ok {
		return nil, privFail("egress_profiles[%s] must be an object", egress)
	}
	allowedKeys := map[string]bool{
		"bridge": true, "subnet_cidr": true, "upstream_dns": true,
		"uplink_iface": true, "local_dns_forward": true, "vpn_gateway_ips": true,
	}
	var unknown []string
	for k := range profile {
		if !allowedKeys[k] {
			unknown = append(unknown, k)
		}
	}
	if len(unknown) > 0 {
		sort.Strings(unknown)
		return nil, privFail("egress_profiles[%s] has unknown keys: %s", egress, strings.Join(unknown, ","))
	}

	bridge, okB := profile["bridge"].(string)
	if !okB || !reUSBNetBridge.MatchString(bridge) {
		return nil, privFail("egress_profiles[%s].bridge must match ^br-stpusb-(dir|vpn)$", egress)
	}
	expectedBridge := USBNetEgressBridgeName[egress]
	if bridge != expectedBridge {
		return nil, privFail("egress_profiles[%s].bridge must be %s, got %q", egress, expectedBridge, bridge)
	}

	cidrRaw, okC := profile["subnet_cidr"].(string)
	if !okC {
		return nil, privFail("egress_profiles[%s].subnet_cidr must be a string", egress)
	}
	prefix, err := validateUSBNetSubnetCIDR(cidrRaw)
	if err != nil {
		return nil, privFail("egress_profiles[%s].subnet_cidr %v", egress, err)
	}
	bits := prefix.Bits()
	netAddr := prefix.Addr()
	netBytes := netAddr.As4()
	netU32 := binary.BigEndian.Uint32(netBytes[:])
	maskU32 := uint32(0xffffffff) << uint(32-bits)
	bcastU32 := netU32 | ^maskU32

	dnsListRaw, okD := profile["upstream_dns"].([]any)
	if !okD || len(dnsListRaw) < 1 || len(dnsListRaw) > 8 {
		return nil, privFail("egress_profiles[%s].upstream_dns must be a list of 1..8 IPv4 addresses", egress)
	}
	var validatedDNS []string
	seenDNS := make(map[string]bool, len(dnsListRaw))
	for idx, item := range dnsListRaw {
		ipStr, err := validateIPv4Unicast(item, fmt.Sprintf("egress_profiles[%s].upstream_dns[%d]", egress, idx))
		if err != nil {
			return nil, err
		}
		if !seenDNS[ipStr] {
			seenDNS[ipStr] = true
			validatedDNS = append(validatedDNS, ipStr)
		}
	}

	uplink := ""
	if rawUplink, present := profile["uplink_iface"]; present && rawUplink != nil {
		uStr, okU := rawUplink.(string)
		if !okU || !reUSBNetIface.MatchString(uStr) || uStr == "lo" || uStr == "docker0" || strings.HasPrefix(uStr, "br-") {
			return nil, privFail("egress_profiles[%s].uplink_iface invalid: %v", egress, rawUplink)
		}
		uplink = uStr
	}

	localDNSForward := false
	if rawLocal, present := profile["local_dns_forward"]; present {
		b, okL := rawLocal.(bool)
		if !okL {
			return nil, privFail("egress_profiles[%s].local_dns_forward must be a boolean", egress)
		}
		localDNSForward = b
	}

	var vpnGateways []string
	if rawGWs, present := profile["vpn_gateway_ips"]; present {
		gwList, okG := rawGWs.([]any)
		if !okG || len(gwList) > 8 {
			return nil, privFail("egress_profiles[%s].vpn_gateway_ips must be a list of <= 8 IPv4 addresses", egress)
		}
		for idx, item := range gwList {
			ipStr, err := validateIPv4Unicast(item, fmt.Sprintf("egress_profiles[%s].vpn_gateway_ips[%d]", egress, idx))
			if err != nil {
				return nil, err
			}
			vpnGateways = append(vpnGateways, ipStr)
		}
	}

	return &USBNetProfile{
		Bridge:          bridge,
		SubnetCIDR:      prefix.String(),
		PrefixLen:       bits,
		GatewayIP:       addrFromU32(netU32 + 1).String(),
		DHCPStart:       addrFromU32(netU32 + 2).String(),
		DHCPEnd:         addrFromU32(bcastU32 - 1).String(),
		Netmask:         addrFromU32(maskU32).String(),
		UpstreamDNS:     validatedDNS,
		UplinkIface:     uplink,
		LocalDNSForward: localDNSForward,
		VPNGatewayIPs:   vpnGateways,
	}, nil
}

// ParseUSBNetConf strictly parses /etc/stp-usbnet.conf (ADR-0037 D10.2).
// Returns *USBNetDisabledError if usbnet_enabled != true, or *PrivError on
// malformed JSON or schema violations.
func ParseUSBNetConf(body []byte) (*USBNetConf, error) {
	raw, err := decodeJSONStrict(body)
	if err != nil {
		return nil, privFail("usbnet config is not valid JSON: %v", err)
	}
	doc, ok := raw.(map[string]any)
	if !ok {
		return nil, privFail("usbnet config must be a JSON object")
	}
	allowedKeys := map[string]bool{
		"usbnet_enabled": true, "host_id": true, "control_plane_verify_pubkey": true,
		"allowed_usb_ports": true, "allowed_egresses": true, "egress_profiles": true,
		"usbnet_max_devices": true,
	}
	var unknown []string
	for k := range doc {
		if !allowedKeys[k] {
			unknown = append(unknown, k)
		}
	}
	if len(unknown) > 0 {
		sort.Strings(unknown)
		return nil, privFail("usbnet config has unknown keys: %s", strings.Join(unknown, ","))
	}

	enabled := false
	if rawEnabled, present := doc["usbnet_enabled"]; present {
		b, okE := rawEnabled.(bool)
		if !okE {
			return nil, privFail("usbnet_enabled must be a boolean")
		}
		enabled = b
	}

	maxDevices := USBNetDefaultMaxDevices
	if rawMax, present := doc["usbnet_max_devices"]; present {
		v, okM := strictJSONInt(rawMax)
		if !okM || v < USBNetMinMaxDevices || v > USBNetMaxMaxDevices {
			return nil, privFail("usbnet_max_devices must be an integer within %d..%d", USBNetMinMaxDevices, USBNetMaxMaxDevices)
		}
		maxDevices = int(v)
	}

	if v, present := doc["allowed_usb_ports"]; present {
		if _, isList := v.([]any); !isList {
			return nil, privFail("allowed_usb_ports must be a list")
		}
	}
	if v, present := doc["allowed_egresses"]; present {
		if _, isList := v.([]any); !isList {
			return nil, privFail("allowed_egresses must be a list")
		}
	}
	if v, present := doc["egress_profiles"]; present {
		if _, isObj := v.(map[string]any); !isObj {
			return nil, privFail("egress_profiles must be an object")
		}
	}

	if !enabled {
		return nil, &USBNetDisabledError{Msg: "usbnet_enabled is false"}
	}

	hostID, okH := doc["host_id"].(string)
	if !okH || !reUSBNetID.MatchString(hostID) {
		return nil, privFail("host_id must match [A-Za-z0-9._:-]{1,128}")
	}

	rawPubkey, _ := doc["control_plane_verify_pubkey"].(string)
	pubkey, err := ParseEd25519Pubkey(rawPubkey)
	if err != nil {
		return nil, err
	}

	portsRaw, okP := doc["allowed_usb_ports"].([]any)
	if !okP || len(portsRaw) == 0 {
		return nil, privFail("allowed_usb_ports must be a non-empty list when usbnet_enabled is true")
	}
	allowedPorts := make([]string, 0, len(portsRaw))
	seenPorts := make(map[string]bool, len(portsRaw))
	for _, item := range portsRaw {
		port, okS := item.(string)
		if !okS || !reUSBPort.MatchString(port) {
			return nil, privFail("allowed_usb_ports contains invalid USB port: %v", item)
		}
		if seenPorts[port] {
			return nil, privFail("allowed_usb_ports contains duplicate port: %s", port)
		}
		seenPorts[port] = true
		allowedPorts = append(allowedPorts, port)
	}

	egressesRaw, okEg := doc["allowed_egresses"].([]any)
	if !okEg || len(egressesRaw) == 0 {
		return nil, privFail("allowed_egresses must be a non-empty list when usbnet_enabled is true")
	}
	allowedEgresses := make([]string, 0, len(egressesRaw))
	seenEgresses := make(map[string]bool, len(egressesRaw))
	for _, item := range egressesRaw {
		eg, okS := item.(string)
		if !okS || !containsStr(USBNetAllowedEgressChoices, eg) {
			return nil, privFail("allowed_egresses contains unsupported egress: %v", item)
		}
		if seenEgresses[eg] {
			return nil, privFail("allowed_egresses contains duplicate egress: %s", eg)
		}
		seenEgresses[eg] = true
		allowedEgresses = append(allowedEgresses, eg)
	}

	profilesRaw, okProf := doc["egress_profiles"].(map[string]any)
	if !okProf {
		return nil, privFail("egress_profiles must be an object")
	}
	profiles := make(map[string]*USBNetProfile, len(profilesRaw))
	for eg, pDoc := range profilesRaw {
		if !containsStr(USBNetAllowedEgressChoices, eg) {
			return nil, privFail("egress_profiles contains unsupported egress key: %q", eg)
		}
		prof, err := validateUSBNetProfile(eg, pDoc)
		if err != nil {
			return nil, err
		}
		profiles[eg] = prof
	}
	for _, eg := range allowedEgresses {
		if _, exists := profiles[eg]; !exists {
			return nil, privFail("egress_profiles missing definition for allowed egress %q", eg)
		}
	}
	subnets := make(map[string]string, len(profiles))
	for eg, prof := range profiles {
		subnets[eg] = prof.SubnetCIDR
	}
	if err := validateUSBNetSubnetsDisjoint(subnets); err != nil {
		return nil, err
	}

	return &USBNetConf{
		USBNetEnabled:         true,
		HostID:                hostID,
		ControlPlaneVerifyKey: pubkey,
		AllowedUSBPorts:       allowedPorts,
		AllowedEgresses:       allowedEgresses,
		EgressProfiles:        profiles,
		USBNetMaxDevices:      maxDevices,
	}, nil
}

func (rt *Runtime) loadUSBNetConf() (*USBNetConf, error) {
	parentDir := filepath.Dir(rt.USBNetConfPath)
	if parentDir == "" {
		parentDir = "/"
	}
	var parentMeta unix.Stat_t
	if err := unix.Lstat(parentDir, &parentMeta); err != nil {
		return nil, privFail("cannot stat usbnet config parent dir %s: %v", parentDir, err)
	}
	if (parentMeta.Mode & unix.S_IFMT) != unix.S_IFDIR {
		return nil, privFail("usbnet config parent dir must be a real directory: %s", parentDir)
	}
	if parentMeta.Uid != rt.USBNetTrustedUID || (parentMeta.Mode&0o022) != 0 {
		return nil, privFail(
			"usbnet config parent dir must be owned by uid %d and not group/other writable: %s",
			rt.USBNetTrustedUID, parentDir,
		)
	}

	fd, err := unix.Open(rt.USBNetConfPath, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		if errors.Is(err, unix.ENOENT) {
			return nil, privFail(
				"cannot open usbnet config %s: [Errno 2] No such file or directory: '%s'",
				rt.USBNetConfPath, rt.USBNetConfPath,
			)
		}
		return nil, privFail("cannot open usbnet config %s: %v", rt.USBNetConfPath, err)
	}
	defer func() { _ = unix.Close(fd) }()

	var meta unix.Stat_t
	if err := unix.Fstat(fd, &meta); err != nil {
		return nil, privFail("cannot fstat usbnet config %s: %v", rt.USBNetConfPath, err)
	}
	if (meta.Mode & unix.S_IFMT) != unix.S_IFREG {
		return nil, privFail("usbnet config must be a regular file: %s", rt.USBNetConfPath)
	}
	if meta.Uid != rt.USBNetTrustedUID || meta.Gid != rt.USBNetTrustedGID {
		return nil, privFail("usbnet config must be owned by %d:%d: %s", rt.USBNetTrustedUID, rt.USBNetTrustedGID, rt.USBNetConfPath)
	}
	if (meta.Mode & 0o022) != 0 {
		return nil, privFail("usbnet config must not be group/other writable: %s", rt.USBNetConfPath)
	}
	if meta.Size > USBNetMaxConfBytes {
		return nil, privFail("usbnet config exceeds %d bytes", USBNetMaxConfBytes)
	}
	body, err := readBoundedFD(fd, USBNetMaxConfBytes)
	if err != nil {
		return nil, privFail("usbnet config exceeds %d bytes", USBNetMaxConfBytes)
	}
	return ParseUSBNetConf(body)
}

// USBNetBinding represents one active session binding in usbnet-bindings.json.
type USBNetBinding struct {
	SessionID    string `json:"session_id"`
	Generation   int64  `json:"generation"`
	State        string `json:"state"`
	Egress       string `json:"egress"`
	DeviceSerial string `json:"device_serial"`
	Iface        string `json:"iface"`
	IfIndex      int64  `json:"ifindex"`
	USBDevpath   string `json:"usb_devpath"`
	MAC          string `json:"mac"`
	AttachedAt   int64  `json:"attached_at"`
}

// USBNetRevokedSession records a revoked (session_id, generation) entry.
type USBNetRevokedSession struct {
	SessionID    string `json:"session_id"`
	Generation   int64  `json:"generation"`
	DeviceSerial string `json:"device_serial"`
	RevokedAt    int64  `json:"revoked_at"`
}

// USBNetRevocationState holds all three D10.3 revocation barriers.
type USBNetRevocationState struct {
	RevokedSessions              []USBNetRevokedSession `json:"revoked_sessions"`
	MinAllowedGenerationBySerial map[string]int64       `json:"min_allowed_generation_by_serial"`
	MinAllowedIATByEgress        map[string]int64       `json:"min_allowed_iat_by_egress"`
}

// USBNetLedger is the persisted schema=1 state in /run/stp-agent-priv/usbnet-bindings.json.
type USBNetLedger struct {
	Schema          int                       `json:"schema"`
	ActiveBindings  map[string]*USBNetBinding `json:"active_bindings"`
	RevocationState USBNetRevocationState     `json:"revocation_state"`
}

func usbnetBindingKey(sessionID string, generation int64) string {
	return fmt.Sprintf("%s#%d", sessionID, generation)
}

func emptyUSBNetLedger() *USBNetLedger {
	return &USBNetLedger{
		Schema:         1,
		ActiveBindings: make(map[string]*USBNetBinding),
		RevocationState: USBNetRevocationState{
			RevokedSessions:              []USBNetRevokedSession{},
			MinAllowedGenerationBySerial: make(map[string]int64),
			MinAllowedIATByEgress:        make(map[string]int64),
		},
	}
}

func parseAndValidateUSBNetLedger(raw any) (*USBNetLedger, error) {
	doc, ok := raw.(map[string]any)
	if !ok {
		return nil, privFail("usbnet ledger must be an object with schema=1")
	}
	schemaVer, okSch := strictJSONInt(doc["schema"])
	if !okSch || schemaVer != 1 {
		return nil, privFail("usbnet ledger must be an object with schema=1")
	}
	activeRaw, okA := doc["active_bindings"].(map[string]any)
	revRaw, okR := doc["revocation_state"].(map[string]any)
	if !okA || !okR {
		return nil, privFail("usbnet ledger missing active_bindings or revocation_state")
	}

	seenPorts := make(map[string]bool)
	seenIfaces := make(map[string]bool)
	normActive := make(map[string]*USBNetBinding, len(activeRaw))
	for key, entryAny := range activeRaw {
		entry, ok := entryAny.(map[string]any)
		if !ok {
			return nil, privFail("usbnet ledger active_bindings entry malformed")
		}
		sid, okSID := entry["session_id"].(string)
		gen, okGen := strictJSONInt(entry["generation"])
		state, okState := entry["state"].(string)
		egress, okEg := entry["egress"].(string)
		serial, okSer := entry["device_serial"].(string)
		iface, okIf := entry["iface"].(string)
		ifindex, okIdx := strictJSONInt(entry["ifindex"])
		devpath, okDev := entry["usb_devpath"].(string)
		mac, okMAC := entry["mac"].(string)
		attachedAt, okAtt := strictJSONInt(entry["attached_at"])
		if !okSID || !reUSBNetID.MatchString(sid) ||
			!okGen || gen < 1 ||
			key != usbnetBindingKey(sid, gen) ||
			!okState || (state != "attaching" && state != "attached") ||
			!okEg || !containsStr(USBNetAllowedEgressChoices, egress) ||
			!okSer || !reUSBNetSerial.MatchString(serial) ||
			!okIf || !reUSBNetIface.MatchString(iface) ||
			!okIdx || ifindex < 1 ||
			!okDev || !reUSBPort.MatchString(devpath) ||
			!okMAC || !reUSBNetMAC.MatchString(mac) ||
			!okAtt || attachedAt < 0 {
			return nil, privFail("usbnet ledger active_bindings[%s] has invalid fields", key)
		}
		if seenPorts[devpath] {
			return nil, privFail("usbnet ledger duplicate usb_devpath %s in active_bindings", devpath)
		}
		if seenIfaces[iface] {
			return nil, privFail("usbnet ledger duplicate iface %s in active_bindings", iface)
		}
		seenPorts[devpath] = true
		seenIfaces[iface] = true
		normActive[key] = &USBNetBinding{
			SessionID:    sid,
			Generation:   gen,
			State:        state,
			Egress:       egress,
			DeviceSerial: serial,
			Iface:        iface,
			IfIndex:      ifindex,
			USBDevpath:   devpath,
			MAC:          strings.ToLower(mac),
			AttachedAt:   attachedAt,
		}
	}

	revokedRaw, okRev := revRaw["revoked_sessions"].([]any)
	minGenRaw, okMG := revRaw["min_allowed_generation_by_serial"].(map[string]any)
	minIATRaw, okMI := revRaw["min_allowed_iat_by_egress"].(map[string]any)
	if !okRev || !okMG || !okMI {
		return nil, privFail("usbnet ledger revocation_state malformed")
	}

	normRevoked := make([]USBNetRevokedSession, 0, len(revokedRaw))
	for _, itemAny := range revokedRaw {
		item, ok := itemAny.(map[string]any)
		if !ok {
			return nil, privFail("usbnet ledger revoked_sessions entry malformed")
		}
		sid, okSID := item["session_id"].(string)
		gen, okGen := strictJSONInt(item["generation"])
		serial := ""
		if rawSer, exists := item["device_serial"]; exists {
			s, okS := rawSer.(string)
			if !okS {
				return nil, privFail("usbnet ledger revoked_sessions entry has invalid fields")
			}
			serial = s
		}
		revokedAt, okAt := strictJSONInt(item["revoked_at"])
		if !okSID || !reUSBNetID.MatchString(sid) ||
			!okGen || gen < 1 ||
			(serial != "" && !reUSBNetSerial.MatchString(serial)) ||
			!okAt || revokedAt < 0 {
			return nil, privFail("usbnet ledger revoked_sessions entry has invalid fields")
		}
		normRevoked = append(normRevoked, USBNetRevokedSession{
			SessionID:    sid,
			Generation:   gen,
			DeviceSerial: serial,
			RevokedAt:    revokedAt,
		})
	}

	normMinGen := make(map[string]int64, len(minGenRaw))
	for serial, valAny := range minGenRaw {
		val, okV := strictJSONInt(valAny)
		if !reUSBNetSerial.MatchString(serial) || !okV || val < 0 {
			return nil, privFail("usbnet ledger min_allowed_generation_by_serial invalid entry")
		}
		normMinGen[serial] = val
	}

	normMinIAT := make(map[string]int64, len(minIATRaw))
	for egress, valAny := range minIATRaw {
		val, okV := strictJSONInt(valAny)
		if !containsStr(USBNetAllowedEgressChoices, egress) || !okV || val < 0 {
			return nil, privFail("usbnet ledger min_allowed_iat_by_egress invalid entry")
		}
		normMinIAT[egress] = val
	}

	return &USBNetLedger{
		Schema:         1,
		ActiveBindings: normActive,
		RevocationState: USBNetRevocationState{
			RevokedSessions:              normRevoked,
			MinAllowedGenerationBySerial: normMinGen,
			MinAllowedIATByEgress:        normMinIAT,
		},
	}, nil
}

func validateLedgerStruct(ledger *USBNetLedger) error {
	rawBytes, err := json.Marshal(ledger)
	if err != nil {
		return privFail("cannot marshal usbnet ledger: %v", err)
	}
	raw, err := decodeJSONStrict(rawBytes)
	if err != nil {
		return privFail("usbnet ledger validation failed: %v", err)
	}
	_, err = parseAndValidateUSBNetLedger(raw)
	return err
}

func gcRevokedSessions(ledger *USBNetLedger, now int64) {
	minGen := ledger.RevocationState.MinAllowedGenerationBySerial
	kept := make([]USBNetRevokedSession, 0, len(ledger.RevocationState.RevokedSessions))
	type pair struct {
		sid string
		gen int64
	}
	seen := make(map[pair]bool)
	for _, item := range ledger.RevocationState.RevokedSessions {
		p := pair{item.SessionID, item.Generation}
		if seen[p] {
			continue
		}
		var floorGen int64
		if item.DeviceSerial != "" {
			floorGen = minGen[item.DeviceSerial]
		}
		if item.Generation < floorGen {
			continue
		}
		if now-item.RevokedAt > USBNetRevokedGCAgeSeconds {
			continue
		}
		seen[p] = true
		kept = append(kept, item)
	}
	ledger.RevocationState.RevokedSessions = kept
}

func recordRevocation(ledger *USBNetLedger, sessionID string, generation int64, deviceSerial string, now int64, advanceWatermark bool) {
	rev := &ledger.RevocationState
	updated := false
	for i := range rev.RevokedSessions {
		if rev.RevokedSessions[i].SessionID == sessionID && rev.RevokedSessions[i].Generation == generation {
			if deviceSerial != "" && rev.RevokedSessions[i].DeviceSerial == "" {
				rev.RevokedSessions[i].DeviceSerial = deviceSerial
			}
			if now > rev.RevokedSessions[i].RevokedAt {
				rev.RevokedSessions[i].RevokedAt = now
			}
			updated = true
			break
		}
	}
	if !updated {
		rev.RevokedSessions = append(rev.RevokedSessions, USBNetRevokedSession{
			SessionID:    sessionID,
			Generation:   generation,
			DeviceSerial: deviceSerial,
			RevokedAt:    now,
		})
	}
	if advanceWatermark && deviceSerial != "" {
		if generation > rev.MinAllowedGenerationBySerial[deviceSerial] {
			rev.MinAllowedGenerationBySerial[deviceSerial] = generation
		}
	}
}

func (rt *Runtime) openUSBNetRunDir(create bool) (int, error) {
	runDir := rt.USBNetRunDir
	if !create && !lexists(runDir) {
		return -1, nil
	}
	parentDir := filepath.Dir(runDir)
	if parentDir == "" {
		parentDir = "/"
	}
	name := filepath.Base(runDir)
	if name == "" || name == "/" || name == "." {
		return -1, privFail("invalid USBNET_RUN_DIR: %s", runDir)
	}

	parentFD, err := openDirectory(parentDir, unix.AT_FDCWD, false)
	if err != nil {
		return -1, privFail("cannot open usbnet run parent dir %s: %v", parentDir, err)
	}
	var dirFD int
	created := false
	openErr := func() error {
		defer func() { _ = unix.Close(parentFD) }()
		var pMeta unix.Stat_t
		if err := unix.Fstat(parentFD, &pMeta); err != nil {
			return privFail("cannot fstat usbnet run parent dir %s: %v", parentDir, err)
		}
		if pMeta.Uid != rt.USBNetTrustedUID || (pMeta.Mode&0o022) != 0 {
			return privFail("usbnet run parent dir must be trusted and not group/other writable: %s", parentDir)
		}
		if create {
			if mkErr := unix.Mkdirat(parentFD, name, 0o700); mkErr == nil {
				created = true
			} else if !errors.Is(mkErr, unix.EEXIST) {
				return privFail("cannot create usbnet run dir %s: %v", runDir, mkErr)
			}
		}
		fd, oErr := unix.Openat(parentFD, name, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
		if oErr != nil {
			return privFail("cannot open usbnet run dir %s (must be real 0700 dir): %v", runDir, oErr)
		}
		dirFD = fd
		return nil
	}()
	if openErr != nil {
		return -1, openErr
	}

	if created {
		if err := unix.Fchmod(dirFD, 0o700); err != nil {
			_ = unix.Close(dirFD)
			return -1, privFail("cannot chmod usbnet run dir: %v", err)
		}
		if os.Geteuid() == 0 {
			_ = unix.Fchown(dirFD, int(rt.USBNetTrustedUID), int(rt.USBNetTrustedGID))
		}
	}
	var meta unix.Stat_t
	if err := unix.Fstat(dirFD, &meta); err != nil {
		_ = unix.Close(dirFD)
		return -1, privFail("cannot fstat usbnet run dir: %v", err)
	}
	if (meta.Mode & unix.S_IFMT) != unix.S_IFDIR {
		_ = unix.Close(dirFD)
		return -1, privFail("usbnet run dir is not a directory: %s", runDir)
	}
	if meta.Uid != rt.USBNetTrustedUID || meta.Gid != rt.USBNetTrustedGID {
		_ = unix.Close(dirFD)
		return -1, privFail("usbnet run dir must be owned by %d:%d", rt.USBNetTrustedUID, rt.USBNetTrustedGID)
	}
	if (meta.Mode & 0o777) != 0o700 {
		_ = unix.Close(dirFD)
		return -1, privFail("usbnet run dir must have mode 0700, got %o", meta.Mode&0o777)
	}
	return dirFD, nil
}

func (rt *Runtime) readUSBNetLedgerAt(dirFD int) (*USBNetLedger, error) {
	fd, err := unix.Openat(dirFD, USBNetLedgerFilename, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		if errors.Is(err, unix.ENOENT) {
			return emptyUSBNetLedger(), nil
		}
		return nil, privFail("cannot open usbnet ledger: %v", err)
	}
	defer func() { _ = unix.Close(fd) }()

	var meta unix.Stat_t
	if err := unix.Fstat(fd, &meta); err != nil {
		return nil, privFail("cannot fstat usbnet ledger: %v", err)
	}
	if (meta.Mode & unix.S_IFMT) != unix.S_IFREG {
		return nil, privFail("usbnet ledger must be a regular file")
	}
	if meta.Uid != rt.USBNetTrustedUID || meta.Gid != rt.USBNetTrustedGID {
		return nil, privFail("usbnet ledger must be owned by %d:%d", rt.USBNetTrustedUID, rt.USBNetTrustedGID)
	}
	if (meta.Mode & 0o777) != 0o600 {
		return nil, privFail("usbnet ledger must have mode 0600, got %o", meta.Mode&0o777)
	}
	if meta.Size > USBNetMaxLedgerBytes {
		return nil, privFail("usbnet ledger exceeds size limit")
	}
	body, err := readBoundedFD(fd, USBNetMaxLedgerBytes)
	if err != nil {
		return nil, privFail("usbnet ledger exceeds size limit")
	}
	raw, err := decodeJSONStrict(body)
	if err != nil {
		return nil, privFail("usbnet ledger is corrupted JSON: %v", err)
	}
	return parseAndValidateUSBNetLedger(raw)
}

func (rt *Runtime) writeUSBNetLedgerAt(dirFD int, ledger *USBNetLedger) error {
	if err := validateLedgerStruct(ledger); err != nil {
		return err
	}
	body, err := json.MarshalIndent(ledger, "", "  ")
	if err != nil {
		return privFail("cannot marshal usbnet ledger: %v", err)
	}
	body = append(body, '\n')
	var uidPtr, gidPtr *uint32
	if os.Geteuid() == 0 {
		u := rt.USBNetTrustedUID
		g := rt.USBNetTrustedGID
		uidPtr = &u
		gidPtr = &g
	}
	return atomicWriteAt(dirFD, USBNetLedgerFilename, body, 0o600, uidPtr, gidPtr, ".usbnet-bindings-", true)
}

func (rt *Runtime) withLockedUSBNetLedger(fn func(dirFD int, ledger *USBNetLedger) (int, error)) (int, error) {
	dirFD, err := rt.openUSBNetRunDir(true)
	if err != nil {
		return 0, err
	}
	defer func() { _ = unix.Close(dirFD) }()

	lockFD, err := unix.Openat(
		dirFD, USBNetLockFilename,
		unix.O_RDWR|unix.O_CREAT|unix.O_NOFOLLOW|unix.O_CLOEXEC,
		0o600,
	)
	if err != nil {
		return 0, privFail("cannot open usbnet ledger lock file: %v", err)
	}
	defer func() {
		_ = unix.Flock(lockFD, unix.LOCK_UN)
		_ = unix.Close(lockFD)
	}()

	var lMeta unix.Stat_t
	if err := unix.Fstat(lockFD, &lMeta); err != nil {
		return 0, privFail("cannot fstat usbnet ledger lock: %v", err)
	}
	if (lMeta.Mode & unix.S_IFMT) != unix.S_IFREG {
		return 0, privFail("usbnet ledger lock must be a regular file")
	}
	if lMeta.Uid != rt.USBNetTrustedUID || lMeta.Gid != rt.USBNetTrustedGID {
		return 0, privFail("usbnet ledger lock owner mismatch")
	}
	if (lMeta.Mode & 0o077) != 0 {
		_ = unix.Fchmod(lockFD, 0o600)
	}
	if err := unix.Flock(lockFD, unix.LOCK_EX); err != nil {
		return 0, privFail("cannot lock usbnet ledger: %v", err)
	}

	ledger, err := rt.readUSBNetLedgerAt(dirFD)
	if err != nil {
		return 0, err
	}
	return fn(dirFD, ledger)
}

// USBNetGrant holds a cryptographically verified control-plane grant payload.
type USBNetGrant struct {
	SessionID    string
	Generation   int64
	HostID       string
	DeviceSerial string
	USBDevpath   string
	Egress       string
	IAT          int64
	EXP          int64
}

// VerifyUSBNetGrant validates an Ed25519-signed `<b64url_json>.<b64url_sig>`
// usbnet_grant token (ADR-0037 D10.4).
func VerifyUSBNetGrant(token string, conf *USBNetConf, expectDevpath string, now int64) (*USBNetGrant, error) {
	if strings.Count(token, ".") != 1 || len(token) > 8192 {
		return nil, privFail("grant token format invalid")
	}
	payloadSeg, sigSeg, _ := strings.Cut(token, ".")
	sigBytes, err := b64URLDecodeNoPad(sigSeg, "grant signature")
	if err != nil {
		return nil, err
	}
	if len(sigBytes) != ed25519.SignatureSize {
		return nil, privFail("grant Ed25519 signature must be 64 bytes")
	}
	if !ed25519.Verify(conf.ControlPlaneVerifyKey, []byte(payloadSeg), sigBytes) {
		return nil, privFail("grant Ed25519 signature verification failed")
	}

	payloadBytes, err := b64URLDecodeNoPad(payloadSeg, "grant payload")
	if err != nil {
		return nil, err
	}
	raw, err := decodeJSONStrict(payloadBytes)
	if err != nil {
		return nil, privFail("grant payload is not valid JSON: %v", err)
	}
	payload, ok := raw.(map[string]any)
	if !ok || !exactKeysMatch(
		payload,
		"session_id", "generation", "host_id", "device_serial",
		"usb_devpath", "egress", "iat", "exp",
	) {
		return nil, privFail("grant payload keys invalid")
	}

	sid, okSID := payload["session_id"].(string)
	gen, okGen := strictJSONInt(payload["generation"])
	hostID, okHost := payload["host_id"].(string)
	serial, okSer := payload["device_serial"].(string)
	devpath, okDev := payload["usb_devpath"].(string)
	egress, okEg := payload["egress"].(string)
	iat, okIAT := strictJSONInt(payload["iat"])
	exp, okEXP := strictJSONInt(payload["exp"])

	if !okSID || !reUSBNetID.MatchString(sid) {
		return nil, privFail("grant session_id invalid")
	}
	if !okGen || gen < 1 {
		return nil, privFail("grant generation must be an integer >= 1")
	}
	if !okHost || hostID != conf.HostID {
		return nil, privFail("grant host_id mismatch")
	}
	if !okSer || !reUSBNetSerial.MatchString(serial) {
		return nil, privFail("grant device_serial invalid")
	}
	if !okDev || !reUSBPort.MatchString(devpath) {
		return nil, privFail("grant usb_devpath invalid")
	}
	if !okEg || !containsStr(conf.AllowedEgresses, egress) {
		return nil, privFail("grant egress %q not in allowed_egresses", egress)
	}
	if !okIAT || !okEXP || iat <= 0 || exp <= 0 {
		return nil, privFail("grant iat/exp must be positive integers")
	}

	ttl := exp - iat
	if ttl < USBNetGrantMinTTLSeconds || ttl > USBNetGrantMaxTTLSeconds {
		return nil, privFail(
			"grant lifetime (exp - iat = %d) must be within %d..%d seconds",
			ttl, USBNetGrantMinTTLSeconds, USBNetGrantMaxTTLSeconds,
		)
	}
	if iat > now+USBNetGrantFutureSkewSeconds {
		return nil, privFail("grant iat is too far in the future (iat=%d now=%d)", iat, now)
	}
	if now >= exp {
		return nil, privFail("grant has expired (exp=%d now=%d)", exp, now)
	}
	if devpath != expectDevpath {
		return nil, privFail("grant usb_devpath %s does not match --expect-devpath %s", devpath, expectDevpath)
	}
	if !containsStr(conf.AllowedUSBPorts, devpath) {
		return nil, privFail("grant usb_devpath %s is not in allowed_usb_ports", devpath)
	}

	return &USBNetGrant{
		SessionID:    sid,
		Generation:   gen,
		HostID:       hostID,
		DeviceSerial: serial,
		USBDevpath:   devpath,
		Egress:       egress,
		IAT:          iat,
		EXP:          exp,
	}, nil
}

func checkGrantRevocationBarriers(ledger *USBNetLedger, grant *USBNetGrant) string {
	rev := ledger.RevocationState
	for _, item := range rev.RevokedSessions {
		if item.SessionID == grant.SessionID && item.Generation == grant.Generation {
			return fmt.Sprintf("revoked_session(%s#%d)", grant.SessionID, grant.Generation)
		}
	}
	if minGen := rev.MinAllowedGenerationBySerial[grant.DeviceSerial]; grant.Generation < minGen {
		return fmt.Sprintf("generation_below_watermark(serial=%s gen=%d min=%d)", grant.DeviceSerial, grant.Generation, minGen)
	}
	if minIAT := rev.MinAllowedIATByEgress[grant.Egress]; grant.IAT <= minIAT {
		return fmt.Sprintf("iat_below_egress_barrier(egress=%s iat=%d min=%d)", grant.Egress, grant.IAT, minIAT)
	}
	return ""
}
