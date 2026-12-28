package exporter

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// ControlPlaneAPIError represents a structured non-2xx or envelope error from CP.
type ControlPlaneAPIError struct {
	StatusCode int
	Code       string
	Message    string
}

func (e *ControlPlaneAPIError) Error() string {
	return fmt.Sprintf("exporter cp api error (http=%d code=%s): %s", e.StatusCode, e.Code, e.Message)
}

type apiErrorBody struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

type apiEnvelope[T any] struct {
	Data  *T            `json:"data"`
	Error *apiErrorBody `json:"error"`
}

type httpDetailEnvelope struct {
	Detail json.RawMessage `json:"detail"`
}

// ControlPlaneClient talks to /api/v2/delivery/exports/* using X-STP-Exporter-Token.
type ControlPlaneClient struct {
	BaseURL    string
	Token      string
	HTTPClient *http.Client
}

func refuseRedirect(_ *http.Request, _ []*http.Request) error {
	// Refuse HTTP redirects so custom auth headers (X-STP-Exporter-Token) never leak
	// cross-host and loopback S3 transfers cannot be bounced to unexpected endpoints.
	return http.ErrUseLastResponse
}

// NewControlPlaneClient creates a client for Stage B exporter callbacks.
func NewControlPlaneClient(baseURL, token string, httpClient *http.Client) *ControlPlaneClient {
	if httpClient == nil {
		httpClient = &http.Client{
			Timeout:       60 * time.Second,
			CheckRedirect: refuseRedirect,
		}
	} else if httpClient.CheckRedirect == nil {
		cloned := *httpClient
		cloned.CheckRedirect = refuseRedirect
		httpClient = &cloned
	}
	return &ControlPlaneClient{
		BaseURL:    strings.TrimRight(strings.TrimSpace(baseURL), "/"),
		Token:      strings.TrimSpace(token),
		HTTPClient: httpClient,
	}
}

func (c *ControlPlaneClient) doJSON(
	ctx context.Context,
	method string,
	endpointPath string,
	reqBody any,
	out any,
) error {
	var bodyReader io.Reader
	if reqBody != nil {
		raw, err := json.Marshal(reqBody)
		if err != nil {
			return fmt.Errorf("exporter: marshal request: %w", err)
		}
		bodyReader = bytes.NewReader(raw)
	}
	fullURL := c.BaseURL + endpointPath
	req, err := http.NewRequestWithContext(ctx, method, fullURL, bodyReader)
	if err != nil {
		return fmt.Errorf("exporter: build request %s: %w", endpointPath, err)
	}
	if reqBody != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if c.Token != "" {
		req.Header.Set("X-STP-Exporter-Token", c.Token)
	}
	resp, err := c.HTTPClient.Do(req)
	if err != nil {
		return &TransientError{Err: fmt.Errorf("exporter: call %s: %w", endpointPath, err)}
	}
	defer resp.Body.Close()

	respBytes, err := io.ReadAll(io.LimitReader(resp.Body, 64*1024*1024))
	if err != nil {
		return &TransientError{Err: fmt.Errorf("exporter: read response %s: %w", endpointPath, err)}
	}

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		code, msg := parseErrorPayload(respBytes)
		return &ControlPlaneAPIError{
			StatusCode: resp.StatusCode,
			Code:       code,
			Message:    msg,
		}
	}
	if err := json.Unmarshal(respBytes, out); err != nil {
		return fmt.Errorf("exporter: decode response %s: %w", endpointPath, err)
	}
	return nil
}

func parseErrorPayload(raw []byte) (string, string) {
	// Case 1: ApiResponse {"data": null, "error": {"code": ..., "message": ...}}
	var env apiEnvelope[json.RawMessage]
	if json.Unmarshal(raw, &env) == nil && env.Error != nil && (env.Error.Code != "" || env.Error.Message != "") {
		return env.Error.Code, env.Error.Message
	}
	// Case 2: FastAPI HTTPException {"detail": {"code": ..., "message": ...}} or {"detail": "str"}
	var det httpDetailEnvelope
	if json.Unmarshal(raw, &det) == nil && len(det.Detail) > 0 {
		var obj apiErrorBody
		if json.Unmarshal(det.Detail, &obj) == nil && (obj.Code != "" || obj.Message != "") {
			return obj.Code, obj.Message
		}
		var str string
		if json.Unmarshal(det.Detail, &str) == nil && str != "" {
			return "http_error", str
		}
	}
	snippet := strings.TrimSpace(string(raw))
	if len(snippet) > 300 {
		snippet = snippet[:300]
	}
	return "http_error", snippet
}

// ClaimExport claims an export job and fetches fresh presigned GET URLs.
func (c *ControlPlaneClient) ClaimExport(ctx context.Context, exportID, hostID string) (*ClaimResponse, error) {
	var env apiEnvelope[ClaimResponse]
	path := fmt.Sprintf("/api/v2/delivery/exports/%s/claim", url.PathEscape(exportID))
	if err := c.doJSON(ctx, http.MethodPost, path, ClaimRequest{ExporterHostID: hostID}, &env); err != nil {
		return nil, err
	}
	if env.Error != nil {
		return nil, &ControlPlaneAPIError{StatusCode: 200, Code: env.Error.Code, Message: env.Error.Message}
	}
	if env.Data == nil {
		return nil, fmt.Errorf("exporter: claim response contained empty data")
	}
	return env.Data, nil
}

// RenderFinalXls submits verified local/vendor paths and fetches authoritative xlwt final .xls payloads.
func (c *ControlPlaneClient) RenderFinalXls(ctx context.Context, exportID string, req RenderFinalXlsRequest) (*RenderFinalXlsResponse, error) {
	var env apiEnvelope[RenderFinalXlsResponse]
	path := fmt.Sprintf("/api/v2/delivery/exports/%s/render-final-xls", url.PathEscape(exportID))
	if err := c.doJSON(ctx, http.MethodPost, path, req, &env); err != nil {
		return nil, err
	}
	if env.Error != nil {
		return nil, &ControlPlaneAPIError{StatusCode: 200, Code: env.Error.Code, Message: env.Error.Message}
	}
	if env.Data == nil {
		return nil, fmt.Errorf("exporter: render-final-xls response contained empty data")
	}
	return env.Data, nil
}

// CompleteExport reports terminal SUCCEEDED (with receipt) or FAILED status back to CP.
func (c *ControlPlaneClient) CompleteExport(ctx context.Context, exportID string, req CompleteRequest) (*ExportStatusOut, error) {
	var env apiEnvelope[ExportStatusOut]
	path := fmt.Sprintf("/api/v2/delivery/exports/%s/complete", url.PathEscape(exportID))
	if err := c.doJSON(ctx, http.MethodPost, path, req, &env); err != nil {
		return nil, err
	}
	if env.Error != nil {
		return nil, &ControlPlaneAPIError{StatusCode: 200, Code: env.Error.Code, Message: env.Error.Message}
	}
	if env.Data == nil {
		return nil, fmt.Errorf("exporter: complete response contained empty data")
	}
	return env.Data, nil
}
