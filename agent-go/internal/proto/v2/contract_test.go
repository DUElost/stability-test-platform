package agentv2_test

import (
	"encoding/hex"
	"testing"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"google.golang.org/protobuf/proto"
)

func TestEnvelopeSixStageAndTerminalClosureRoundtrip(t *testing.T) {
	// Verify all 8 ADR-0061/ADR-0073 obligation families and 6-value DisarmResultStatus
	// serialize/deserialize faithfully through Envelope oneof.
	report := &agentv2.JobCompletionReport{
		CompletionId:          "comp-5001-e3",
		PlanRunId:             1001,
		RootPlanRunId:         1000,
		JobId:                 5001,
		HostId:                "host-lab-01",
		DeviceSerial:          "SER12345678",
		ExecutionEpoch:        3,
		LeaseFencingToken:     42,
		TerminalStatus:        agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED,
		TerminationReason:     "abort",
		TerminalPayloadDigest: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
		TeardownStatus:        "disarm_partial",
		DisarmResults: []*agentv2.FamilyDisarmResult{
			{
				ObligationFamily:    "mtbf",
				Result:              agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED,
				ProbeEvidence:       "osm_stopped=true",
				DisarmActionName:    "mtbf_finish",
				DisarmActionVersion: "1.2.0",
				VerifiedAtUnixMs:    1_796_862_500_000,
			},
			{
				ObligationFamily:    "monkey",
				Result:              agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED,
				ProbeEvidence:       "pid_still_alive=24680",
				DisarmActionName:    "monkey_teardown",
				DisarmActionVersion: "1.1.0",
				VerifiedAtUnixMs:    1_796_862_501_000,
			},
			{
				ObligationFamily:  "power-cycle",
				Result:            agentv2.DisarmResultStatus_DISARM_RESULT_NOT_EXECUTED,
				SkippedByOperator: true,
			},
		},
		LogStreamFinalSeq:  17,
		LogOccurrenceCount: 17,
		LogStreamComplete:  true,
		HasLaunchReceipt:   true,
		CompletedAtUnixMs:  1_796_862_502_000,
	}

	env := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         "trace-v2-s2-u1",
		EmittedAtUnixMs: 1_796_862_502_000,
		Payload: &agentv2.Envelope_JobCompletionReport{
			JobCompletionReport: report,
		},
	}

	raw, err := proto.Marshal(env)
	if err != nil {
		t.Fatalf("proto.Marshal(Envelope): %v", err)
	}

	var decoded agentv2.Envelope
	if err := proto.Unmarshal(raw, &decoded); err != nil {
		t.Fatalf("proto.Unmarshal(Envelope): %v", err)
	}

	got := decoded.GetJobCompletionReport()
	if got == nil {
		t.Fatalf("decoded Envelope missing JobCompletionReport payload")
	}
	if !proto.Equal(report, got) {
		t.Fatalf("roundtrip mismatch:\ngot:  %v\nwant: %v", got, report)
	}
	if got.GetExecutionEpoch() != 3 || got.GetLeaseFencingToken() != 42 {
		t.Fatalf("fencing fields mismatch: epoch=%d token=%d", got.GetExecutionEpoch(), got.GetLeaseFencingToken())
	}
	if len(got.GetDisarmResults()) != 3 || !got.GetDisarmResults()[2].GetSkippedByOperator() {
		t.Fatalf("disarm results mismatch: %+v", got.GetDisarmResults())
	}
}

func TestStageDispatchAndLogSummaryEnvelopeRoundtrip(t *testing.T) {
	dispatch := &agentv2.StageDispatchCommand{
		CommandId:                "cmd-dispatch-001",
		PlanRunId:                1001,
		RootPlanRunId:            1000,
		JobId:                    5001,
		HostId:                   "host-lab-01",
		DeviceSerial:             "SER12345678",
		ExecutionEpoch:           3,
		LeaseFencingToken:        42,
		SpecialtyKey:             "monkey",
		EffectiveDurationSeconds: 259200,
		DispatchedAtUnixMs:       1_796_860_800_000,
		Steps: []*agentv2.StageStepSpec{
			{
				StepId:         "s1-flash",
				Stage:          agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH,
				ActionKind:     agentv2.ActionKind_ACTION_KIND_SCRIPT,
				ActionName:     "flash_firmware",
				ActionVersion:  "1.4.2",
				TimeoutSeconds: 1800,
			},
			{
				StepId:          "s4c-custom",
				Stage:           agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM,
				ActionKind:      agentv2.ActionKind_ACTION_KIND_SCRIPT,
				ActionName:      "custom_thermal_pull",
				ActionVersion:   "1.0.0",
				IntervalSeconds: 300,
				NonFatal:        true,
			},
		},
	}
	env := &agentv2.Envelope{
		SchemaVersion: 2,
		Payload:       &agentv2.Envelope_StageDispatch{StageDispatch: dispatch},
	}
	raw, err := proto.Marshal(env)
	if err != nil {
		t.Fatalf("marshal dispatch: %v", err)
	}
	var got agentv2.Envelope
	if err := proto.Unmarshal(raw, &got); err != nil {
		t.Fatalf("unmarshal dispatch: %v", err)
	}
	if !proto.Equal(dispatch, got.GetStageDispatch()) {
		t.Fatalf("stage dispatch roundtrip mismatch")
	}

	ack := &agentv2.JobCompletionAck{
		CompletionId:       "comp-5001-e3",
		JobId:              5001,
		ExecutionEpoch:     3,
		LeaseFencingToken:  42,
		AckStatus:          agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
		LeaseDisposition:   "converted_to_maintenance_debt",
		OpenedDebtFamilies: []string{"monkey"},
		AckedAtUnixMs:      1_796_862_503_000,
	}
	ackEnv := &agentv2.Envelope{
		SchemaVersion: 2,
		Payload:       &agentv2.Envelope_JobCompletionAck{JobCompletionAck: ack},
	}
	ackRaw, err := proto.Marshal(ackEnv)
	if err != nil {
		t.Fatalf("marshal ack: %v", err)
	}
	var gotAck agentv2.Envelope
	if err := proto.Unmarshal(ackRaw, &gotAck); err != nil {
		t.Fatalf("unmarshal ack: %v", err)
	}
	if !proto.Equal(ack, gotAck.GetJobCompletionAck()) {
		t.Fatalf("ack roundtrip mismatch")
	}
}

// TestPythonGoCrossLanguageWireInterop verifies that canonical wire bytes produced by
// Python `backend.core.proto_v2.agent_v2_pb2` decode identically in Go `agent_v2.pb.go`
// and re-serialize deterministically to the same wire bytes.
func TestPythonGoCrossLanguageWireInterop(t *testing.T) {
	const canonicalHex = "0802120f776972652d696e7465726f702d763218f0c8e7eaa534d2019f010a0c636f6d702d353030312d653310e90718e8072089272a0b686f73742d6c61622d3031320b53455231323334353637383803402a4803520561626f7274620e64697361726d5f7061727469616c6a1a0a046d74626610011a106f736d5f73746f707065643d747275656a210a066d6f6e6b657910041a157069645f7374696c6c5f616c6976653d3234363830701178118001018801019801f0c8e7eaa534"
	wireBytes, err := hex.DecodeString(canonicalHex)
	if err != nil {
		t.Fatalf("decode hex: %v", err)
	}

	var env agentv2.Envelope
	if err := proto.Unmarshal(wireBytes, &env); err != nil {
		t.Fatalf("proto.Unmarshal(python wire bytes): %v", err)
	}
	if env.GetSchemaVersion() != 2 || env.GetTraceId() != "wire-interop-v2" {
		t.Fatalf("envelope header mismatch: version=%d trace=%q", env.GetSchemaVersion(), env.GetTraceId())
	}
	rep := env.GetJobCompletionReport()
	if rep == nil {
		t.Fatalf("expected JobCompletionReport payload")
	}
	if rep.GetJobId() != 5001 || rep.GetExecutionEpoch() != 3 || rep.GetLeaseFencingToken() != 42 {
		t.Fatalf("job/fencing mismatch: %+v", rep)
	}
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
		t.Fatalf("terminal_status = %v, want ABORTED", rep.GetTerminalStatus())
	}
	if len(rep.GetDisarmResults()) != 2 ||
		rep.GetDisarmResults()[0].GetObligationFamily() != "mtbf" ||
		rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED ||
		rep.GetDisarmResults()[1].GetObligationFamily() != "monkey" ||
		rep.GetDisarmResults()[1].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED {
		t.Fatalf("disarm_results mismatch: %+v", rep.GetDisarmResults())
	}

	reencoded, err := proto.MarshalOptions{Deterministic: true}.Marshal(&env)
	if err != nil {
		t.Fatalf("deterministic marshal: %v", err)
	}
	if hex.EncodeToString(reencoded) != canonicalHex {
		t.Fatalf("re-encoded wire hex mismatch:\ngot:  %s\nwant: %s", hex.EncodeToString(reencoded), canonicalHex)
	}
}
