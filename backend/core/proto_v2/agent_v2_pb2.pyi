from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Iterable as _Iterable, Mapping as _Mapping, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class WorkflowStage(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    WORKFLOW_STAGE_UNSPECIFIED: _ClassVar[WorkflowStage]
    WORKFLOW_STAGE_FLASH: _ClassVar[WorkflowStage]
    WORKFLOW_STAGE_PRE_TEST: _ClassVar[WorkflowStage]
    WORKFLOW_STAGE_TEST_LAUNCH: _ClassVar[WorkflowStage]
    WORKFLOW_STAGE_LOOP_4A_MONITOR: _ClassVar[WorkflowStage]
    WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL: _ClassVar[WorkflowStage]
    WORKFLOW_STAGE_LOOP_4C_CUSTOM: _ClassVar[WorkflowStage]
    WORKFLOW_STAGE_POST_5A_DISARM: _ClassVar[WorkflowStage]
    WORKFLOW_STAGE_POST_5B_COLLECT: _ClassVar[WorkflowStage]
    WORKFLOW_STAGE_POST_5C_CLEANUP: _ClassVar[WorkflowStage]

class ActionKind(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    ACTION_KIND_UNSPECIFIED: _ClassVar[ActionKind]
    ACTION_KIND_BUILTIN: _ClassVar[ActionKind]
    ACTION_KIND_SCRIPT: _ClassVar[ActionKind]

class DevicePlatform(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    DEVICE_PLATFORM_UNSPECIFIED: _ClassVar[DevicePlatform]
    DEVICE_PLATFORM_MTK: _ClassVar[DevicePlatform]
    DEVICE_PLATFORM_UNISOC: _ClassVar[DevicePlatform]
    DEVICE_PLATFORM_OTHER: _ClassVar[DevicePlatform]

class CollectorHealthStatus(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    COLLECTOR_HEALTH_UNSPECIFIED: _ClassVar[CollectorHealthStatus]
    COLLECTOR_HEALTH_OK: _ClassVar[CollectorHealthStatus]
    COLLECTOR_HEALTH_PERMISSION_DENIED: _ClassVar[CollectorHealthStatus]
    COLLECTOR_HEALTH_STORAGE_FULL: _ClassVar[CollectorHealthStatus]
    COLLECTOR_HEALTH_TOOL_MISSING: _ClassVar[CollectorHealthStatus]
    COLLECTOR_HEALTH_ERROR: _ClassVar[CollectorHealthStatus]

class RiskLevel(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RISK_LEVEL_UNSPECIFIED: _ClassVar[RiskLevel]
    RISK_LEVEL_S: _ClassVar[RiskLevel]
    RISK_LEVEL_A: _ClassVar[RiskLevel]
    RISK_LEVEL_B: _ClassVar[RiskLevel]
    RISK_LEVEL_UNKNOWN: _ClassVar[RiskLevel]

class StageExecutionOutcome(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    STAGE_OUTCOME_UNSPECIFIED: _ClassVar[StageExecutionOutcome]
    STAGE_OUTCOME_RUNNING: _ClassVar[StageExecutionOutcome]
    STAGE_OUTCOME_SUCCEEDED: _ClassVar[StageExecutionOutcome]
    STAGE_OUTCOME_FAILED: _ClassVar[StageExecutionOutcome]
    STAGE_OUTCOME_ABORTED: _ClassVar[StageExecutionOutcome]
    STAGE_OUTCOME_SKIPPED: _ClassVar[StageExecutionOutcome]
    STAGE_OUTCOME_TIMED_OUT: _ClassVar[StageExecutionOutcome]

class DisarmResultStatus(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    DISARM_RESULT_UNSPECIFIED: _ClassVar[DisarmResultStatus]
    DISARM_RESULT_CONFIRMED: _ClassVar[DisarmResultStatus]
    DISARM_RESULT_EXECUTED_UNVERIFIED: _ClassVar[DisarmResultStatus]
    DISARM_RESULT_FAILED: _ClassVar[DisarmResultStatus]
    DISARM_RESULT_READBACK_FAILED: _ClassVar[DisarmResultStatus]
    DISARM_RESULT_NOT_EXECUTED: _ClassVar[DisarmResultStatus]
    DISARM_RESULT_INCOMPLETE: _ClassVar[DisarmResultStatus]

class JobTerminalStatus(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    JOB_TERMINAL_UNSPECIFIED: _ClassVar[JobTerminalStatus]
    JOB_TERMINAL_COMPLETED: _ClassVar[JobTerminalStatus]
    JOB_TERMINAL_FAILED: _ClassVar[JobTerminalStatus]
    JOB_TERMINAL_ABORTED: _ClassVar[JobTerminalStatus]

class TerminalAckStatus(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    TERMINAL_ACK_UNSPECIFIED: _ClassVar[TerminalAckStatus]
    TERMINAL_ACK_ACCEPTED: _ClassVar[TerminalAckStatus]
    TERMINAL_ACK_IDEMPOTENT_DUPLICATE: _ClassVar[TerminalAckStatus]
    TERMINAL_ACK_PAYLOAD_CONFLICT: _ClassVar[TerminalAckStatus]
    TERMINAL_ACK_STALE_EPOCH_OR_LEASE: _ClassVar[TerminalAckStatus]
    TERMINAL_ACK_RETRYABLE_ERROR: _ClassVar[TerminalAckStatus]
WORKFLOW_STAGE_UNSPECIFIED: WorkflowStage
WORKFLOW_STAGE_FLASH: WorkflowStage
WORKFLOW_STAGE_PRE_TEST: WorkflowStage
WORKFLOW_STAGE_TEST_LAUNCH: WorkflowStage
WORKFLOW_STAGE_LOOP_4A_MONITOR: WorkflowStage
WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL: WorkflowStage
WORKFLOW_STAGE_LOOP_4C_CUSTOM: WorkflowStage
WORKFLOW_STAGE_POST_5A_DISARM: WorkflowStage
WORKFLOW_STAGE_POST_5B_COLLECT: WorkflowStage
WORKFLOW_STAGE_POST_5C_CLEANUP: WorkflowStage
ACTION_KIND_UNSPECIFIED: ActionKind
ACTION_KIND_BUILTIN: ActionKind
ACTION_KIND_SCRIPT: ActionKind
DEVICE_PLATFORM_UNSPECIFIED: DevicePlatform
DEVICE_PLATFORM_MTK: DevicePlatform
DEVICE_PLATFORM_UNISOC: DevicePlatform
DEVICE_PLATFORM_OTHER: DevicePlatform
COLLECTOR_HEALTH_UNSPECIFIED: CollectorHealthStatus
COLLECTOR_HEALTH_OK: CollectorHealthStatus
COLLECTOR_HEALTH_PERMISSION_DENIED: CollectorHealthStatus
COLLECTOR_HEALTH_STORAGE_FULL: CollectorHealthStatus
COLLECTOR_HEALTH_TOOL_MISSING: CollectorHealthStatus
COLLECTOR_HEALTH_ERROR: CollectorHealthStatus
RISK_LEVEL_UNSPECIFIED: RiskLevel
RISK_LEVEL_S: RiskLevel
RISK_LEVEL_A: RiskLevel
RISK_LEVEL_B: RiskLevel
RISK_LEVEL_UNKNOWN: RiskLevel
STAGE_OUTCOME_UNSPECIFIED: StageExecutionOutcome
STAGE_OUTCOME_RUNNING: StageExecutionOutcome
STAGE_OUTCOME_SUCCEEDED: StageExecutionOutcome
STAGE_OUTCOME_FAILED: StageExecutionOutcome
STAGE_OUTCOME_ABORTED: StageExecutionOutcome
STAGE_OUTCOME_SKIPPED: StageExecutionOutcome
STAGE_OUTCOME_TIMED_OUT: StageExecutionOutcome
DISARM_RESULT_UNSPECIFIED: DisarmResultStatus
DISARM_RESULT_CONFIRMED: DisarmResultStatus
DISARM_RESULT_EXECUTED_UNVERIFIED: DisarmResultStatus
DISARM_RESULT_FAILED: DisarmResultStatus
DISARM_RESULT_READBACK_FAILED: DisarmResultStatus
DISARM_RESULT_NOT_EXECUTED: DisarmResultStatus
DISARM_RESULT_INCOMPLETE: DisarmResultStatus
JOB_TERMINAL_UNSPECIFIED: JobTerminalStatus
JOB_TERMINAL_COMPLETED: JobTerminalStatus
JOB_TERMINAL_FAILED: JobTerminalStatus
JOB_TERMINAL_ABORTED: JobTerminalStatus
TERMINAL_ACK_UNSPECIFIED: TerminalAckStatus
TERMINAL_ACK_ACCEPTED: TerminalAckStatus
TERMINAL_ACK_IDEMPOTENT_DUPLICATE: TerminalAckStatus
TERMINAL_ACK_PAYLOAD_CONFLICT: TerminalAckStatus
TERMINAL_ACK_STALE_EPOCH_OR_LEASE: TerminalAckStatus
TERMINAL_ACK_RETRYABLE_ERROR: TerminalAckStatus

class PackageDigest(_message.Message):
    __slots__ = ("name", "version", "kind", "sha256")
    NAME_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    name: str
    version: str
    kind: str
    sha256: str
    def __init__(self, name: _Optional[str] = ..., version: _Optional[str] = ..., kind: _Optional[str] = ..., sha256: _Optional[str] = ...) -> None: ...

class HostCapabilitiesSnapshot(_message.Message):
    __slots__ = ("host_id", "agent_version", "priv_version", "capabilities", "installed_packages", "flash_k_lane_limit", "vbus_slot_count", "reported_at_unix_ms")
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    AGENT_VERSION_FIELD_NUMBER: _ClassVar[int]
    PRIV_VERSION_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    INSTALLED_PACKAGES_FIELD_NUMBER: _ClassVar[int]
    FLASH_K_LANE_LIMIT_FIELD_NUMBER: _ClassVar[int]
    VBUS_SLOT_COUNT_FIELD_NUMBER: _ClassVar[int]
    REPORTED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    host_id: str
    agent_version: str
    priv_version: str
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    installed_packages: _containers.RepeatedCompositeFieldContainer[PackageDigest]
    flash_k_lane_limit: int
    vbus_slot_count: int
    reported_at_unix_ms: int
    def __init__(self, host_id: _Optional[str] = ..., agent_version: _Optional[str] = ..., priv_version: _Optional[str] = ..., capabilities: _Optional[_Iterable[str]] = ..., installed_packages: _Optional[_Iterable[_Union[PackageDigest, _Mapping]]] = ..., flash_k_lane_limit: _Optional[int] = ..., vbus_slot_count: _Optional[int] = ..., reported_at_unix_ms: _Optional[int] = ...) -> None: ...

class HostRegisterRequest(_message.Message):
    __slots__ = ("host_id", "agent_instance_id", "auth_key_fingerprint", "capabilities")
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    AGENT_INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    AUTH_KEY_FINGERPRINT_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    host_id: str
    agent_instance_id: str
    auth_key_fingerprint: str
    capabilities: HostCapabilitiesSnapshot
    def __init__(self, host_id: _Optional[str] = ..., agent_instance_id: _Optional[str] = ..., auth_key_fingerprint: _Optional[str] = ..., capabilities: _Optional[_Union[HostCapabilitiesSnapshot, _Mapping]] = ...) -> None: ...

class HostRegisterResponse(_message.Message):
    __slots__ = ("accepted", "assigned_heartbeat_interval_ms", "reject_reason")
    ACCEPTED_FIELD_NUMBER: _ClassVar[int]
    ASSIGNED_HEARTBEAT_INTERVAL_MS_FIELD_NUMBER: _ClassVar[int]
    REJECT_REASON_FIELD_NUMBER: _ClassVar[int]
    accepted: bool
    assigned_heartbeat_interval_ms: int
    reject_reason: str
    def __init__(self, accepted: bool = ..., assigned_heartbeat_interval_ms: _Optional[int] = ..., reject_reason: _Optional[str] = ...) -> None: ...

class DeviceTelemetryDelta(_message.Message):
    __slots__ = ("serial", "host_id", "adb_state", "boot_completed", "product", "model", "build_version", "platform", "battery_level", "temperature_c", "data_free_mb", "usb_path", "observed_at_unix_ms")
    SERIAL_FIELD_NUMBER: _ClassVar[int]
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    ADB_STATE_FIELD_NUMBER: _ClassVar[int]
    BOOT_COMPLETED_FIELD_NUMBER: _ClassVar[int]
    PRODUCT_FIELD_NUMBER: _ClassVar[int]
    MODEL_FIELD_NUMBER: _ClassVar[int]
    BUILD_VERSION_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    BATTERY_LEVEL_FIELD_NUMBER: _ClassVar[int]
    TEMPERATURE_C_FIELD_NUMBER: _ClassVar[int]
    DATA_FREE_MB_FIELD_NUMBER: _ClassVar[int]
    USB_PATH_FIELD_NUMBER: _ClassVar[int]
    OBSERVED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    serial: str
    host_id: str
    adb_state: str
    boot_completed: bool
    product: str
    model: str
    build_version: str
    platform: DevicePlatform
    battery_level: int
    temperature_c: float
    data_free_mb: int
    usb_path: str
    observed_at_unix_ms: int
    def __init__(self, serial: _Optional[str] = ..., host_id: _Optional[str] = ..., adb_state: _Optional[str] = ..., boot_completed: bool = ..., product: _Optional[str] = ..., model: _Optional[str] = ..., build_version: _Optional[str] = ..., platform: _Optional[_Union[DevicePlatform, str]] = ..., battery_level: _Optional[int] = ..., temperature_c: _Optional[float] = ..., data_free_mb: _Optional[int] = ..., usb_path: _Optional[str] = ..., observed_at_unix_ms: _Optional[int] = ...) -> None: ...

class HostTelemetrySnapshot(_message.Message):
    __slots__ = ("host_id", "agent_instance_id", "cpu_percent", "memory_percent", "hdd_free_gb", "active_jobs", "devices", "observed_at_unix_ms")
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    AGENT_INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    CPU_PERCENT_FIELD_NUMBER: _ClassVar[int]
    MEMORY_PERCENT_FIELD_NUMBER: _ClassVar[int]
    HDD_FREE_GB_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_JOBS_FIELD_NUMBER: _ClassVar[int]
    DEVICES_FIELD_NUMBER: _ClassVar[int]
    OBSERVED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    host_id: str
    agent_instance_id: str
    cpu_percent: float
    memory_percent: float
    hdd_free_gb: int
    active_jobs: int
    devices: _containers.RepeatedCompositeFieldContainer[DeviceTelemetryDelta]
    observed_at_unix_ms: int
    def __init__(self, host_id: _Optional[str] = ..., agent_instance_id: _Optional[str] = ..., cpu_percent: _Optional[float] = ..., memory_percent: _Optional[float] = ..., hdd_free_gb: _Optional[int] = ..., active_jobs: _Optional[int] = ..., devices: _Optional[_Iterable[_Union[DeviceTelemetryDelta, _Mapping]]] = ..., observed_at_unix_ms: _Optional[int] = ...) -> None: ...

class StageStepSpec(_message.Message):
    __slots__ = ("step_id", "stage", "action_kind", "action_name", "action_version", "params_json", "timeout_seconds", "interval_seconds", "non_fatal", "required_packages")
    STEP_ID_FIELD_NUMBER: _ClassVar[int]
    STAGE_FIELD_NUMBER: _ClassVar[int]
    ACTION_KIND_FIELD_NUMBER: _ClassVar[int]
    ACTION_NAME_FIELD_NUMBER: _ClassVar[int]
    ACTION_VERSION_FIELD_NUMBER: _ClassVar[int]
    PARAMS_JSON_FIELD_NUMBER: _ClassVar[int]
    TIMEOUT_SECONDS_FIELD_NUMBER: _ClassVar[int]
    INTERVAL_SECONDS_FIELD_NUMBER: _ClassVar[int]
    NON_FATAL_FIELD_NUMBER: _ClassVar[int]
    REQUIRED_PACKAGES_FIELD_NUMBER: _ClassVar[int]
    step_id: str
    stage: WorkflowStage
    action_kind: ActionKind
    action_name: str
    action_version: str
    params_json: str
    timeout_seconds: int
    interval_seconds: int
    non_fatal: bool
    required_packages: _containers.RepeatedCompositeFieldContainer[PackageDigest]
    def __init__(self, step_id: _Optional[str] = ..., stage: _Optional[_Union[WorkflowStage, str]] = ..., action_kind: _Optional[_Union[ActionKind, str]] = ..., action_name: _Optional[str] = ..., action_version: _Optional[str] = ..., params_json: _Optional[str] = ..., timeout_seconds: _Optional[int] = ..., interval_seconds: _Optional[int] = ..., non_fatal: bool = ..., required_packages: _Optional[_Iterable[_Union[PackageDigest, _Mapping]]] = ...) -> None: ...

class StageDispatchCommand(_message.Message):
    __slots__ = ("command_id", "plan_run_id", "root_plan_run_id", "job_id", "host_id", "device_serial", "execution_epoch", "lease_fencing_token", "specialty_key", "effective_duration_seconds", "steps", "dispatched_at_unix_ms")
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    PLAN_RUN_ID_FIELD_NUMBER: _ClassVar[int]
    ROOT_PLAN_RUN_ID_FIELD_NUMBER: _ClassVar[int]
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    DEVICE_SERIAL_FIELD_NUMBER: _ClassVar[int]
    EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    SPECIALTY_KEY_FIELD_NUMBER: _ClassVar[int]
    EFFECTIVE_DURATION_SECONDS_FIELD_NUMBER: _ClassVar[int]
    STEPS_FIELD_NUMBER: _ClassVar[int]
    DISPATCHED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    command_id: str
    plan_run_id: int
    root_plan_run_id: int
    job_id: int
    host_id: str
    device_serial: str
    execution_epoch: int
    lease_fencing_token: int
    specialty_key: str
    effective_duration_seconds: int
    steps: _containers.RepeatedCompositeFieldContainer[StageStepSpec]
    dispatched_at_unix_ms: int
    def __init__(self, command_id: _Optional[str] = ..., plan_run_id: _Optional[int] = ..., root_plan_run_id: _Optional[int] = ..., job_id: _Optional[int] = ..., host_id: _Optional[str] = ..., device_serial: _Optional[str] = ..., execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ..., specialty_key: _Optional[str] = ..., effective_duration_seconds: _Optional[int] = ..., steps: _Optional[_Iterable[_Union[StageStepSpec, _Mapping]]] = ..., dispatched_at_unix_ms: _Optional[int] = ...) -> None: ...

class LaunchReceipt(_message.Message):
    __slots__ = ("job_id", "device_serial", "execution_epoch", "lease_fencing_token", "specialty_key", "active_pid", "process_probe_evidence", "segment_id", "launched_at_unix_ms", "verified")
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    DEVICE_SERIAL_FIELD_NUMBER: _ClassVar[int]
    EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    SPECIALTY_KEY_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_PID_FIELD_NUMBER: _ClassVar[int]
    PROCESS_PROBE_EVIDENCE_FIELD_NUMBER: _ClassVar[int]
    SEGMENT_ID_FIELD_NUMBER: _ClassVar[int]
    LAUNCHED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    VERIFIED_FIELD_NUMBER: _ClassVar[int]
    job_id: int
    device_serial: str
    execution_epoch: int
    lease_fencing_token: int
    specialty_key: str
    active_pid: int
    process_probe_evidence: str
    segment_id: str
    launched_at_unix_ms: int
    verified: bool
    def __init__(self, job_id: _Optional[int] = ..., device_serial: _Optional[str] = ..., execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ..., specialty_key: _Optional[str] = ..., active_pid: _Optional[int] = ..., process_probe_evidence: _Optional[str] = ..., segment_id: _Optional[str] = ..., launched_at_unix_ms: _Optional[int] = ..., verified: bool = ...) -> None: ...

class FamilyDisarmResult(_message.Message):
    __slots__ = ("obligation_family", "result", "probe_evidence", "disarm_action_name", "disarm_action_version", "skipped_by_operator", "verified_at_unix_ms")
    OBLIGATION_FAMILY_FIELD_NUMBER: _ClassVar[int]
    RESULT_FIELD_NUMBER: _ClassVar[int]
    PROBE_EVIDENCE_FIELD_NUMBER: _ClassVar[int]
    DISARM_ACTION_NAME_FIELD_NUMBER: _ClassVar[int]
    DISARM_ACTION_VERSION_FIELD_NUMBER: _ClassVar[int]
    SKIPPED_BY_OPERATOR_FIELD_NUMBER: _ClassVar[int]
    VERIFIED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    obligation_family: str
    result: DisarmResultStatus
    probe_evidence: str
    disarm_action_name: str
    disarm_action_version: str
    skipped_by_operator: bool
    verified_at_unix_ms: int
    def __init__(self, obligation_family: _Optional[str] = ..., result: _Optional[_Union[DisarmResultStatus, str]] = ..., probe_evidence: _Optional[str] = ..., disarm_action_name: _Optional[str] = ..., disarm_action_version: _Optional[str] = ..., skipped_by_operator: bool = ..., verified_at_unix_ms: _Optional[int] = ...) -> None: ...

class StageProgressEvent(_message.Message):
    __slots__ = ("job_id", "device_serial", "execution_epoch", "lease_fencing_token", "stage", "step_id", "outcome", "disarm_results", "message", "metrics_json", "emitted_at_unix_ms")
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    DEVICE_SERIAL_FIELD_NUMBER: _ClassVar[int]
    EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    STAGE_FIELD_NUMBER: _ClassVar[int]
    STEP_ID_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    DISARM_RESULTS_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    METRICS_JSON_FIELD_NUMBER: _ClassVar[int]
    EMITTED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    job_id: int
    device_serial: str
    execution_epoch: int
    lease_fencing_token: int
    stage: WorkflowStage
    step_id: str
    outcome: StageExecutionOutcome
    disarm_results: _containers.RepeatedCompositeFieldContainer[FamilyDisarmResult]
    message: str
    metrics_json: str
    emitted_at_unix_ms: int
    def __init__(self, job_id: _Optional[int] = ..., device_serial: _Optional[str] = ..., execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ..., stage: _Optional[_Union[WorkflowStage, str]] = ..., step_id: _Optional[str] = ..., outcome: _Optional[_Union[StageExecutionOutcome, str]] = ..., disarm_results: _Optional[_Iterable[_Union[FamilyDisarmResult, _Mapping]]] = ..., message: _Optional[str] = ..., metrics_json: _Optional[str] = ..., emitted_at_unix_ms: _Optional[int] = ...) -> None: ...

class AbortCommand(_message.Message):
    __slots__ = ("command_id", "plan_run_id", "job_id", "device_serial", "execution_epoch", "lease_fencing_token", "force", "disarm_timeout_seconds", "skip_disarm", "operator", "reason", "issued_at_unix_ms")
    COMMAND_ID_FIELD_NUMBER: _ClassVar[int]
    PLAN_RUN_ID_FIELD_NUMBER: _ClassVar[int]
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    DEVICE_SERIAL_FIELD_NUMBER: _ClassVar[int]
    EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    FORCE_FIELD_NUMBER: _ClassVar[int]
    DISARM_TIMEOUT_SECONDS_FIELD_NUMBER: _ClassVar[int]
    SKIP_DISARM_FIELD_NUMBER: _ClassVar[int]
    OPERATOR_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    ISSUED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    command_id: str
    plan_run_id: int
    job_id: int
    device_serial: str
    execution_epoch: int
    lease_fencing_token: int
    force: bool
    disarm_timeout_seconds: int
    skip_disarm: bool
    operator: str
    reason: str
    issued_at_unix_ms: int
    def __init__(self, command_id: _Optional[str] = ..., plan_run_id: _Optional[int] = ..., job_id: _Optional[int] = ..., device_serial: _Optional[str] = ..., execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ..., force: bool = ..., disarm_timeout_seconds: _Optional[int] = ..., skip_disarm: bool = ..., operator: _Optional[str] = ..., reason: _Optional[str] = ..., issued_at_unix_ms: _Optional[int] = ...) -> None: ...

class JobResumeRequest(_message.Message):
    __slots__ = ("request_id", "job_id", "host_id", "device_serial", "current_execution_epoch", "lease_fencing_token", "resume_attempt", "requested_at_unix_ms")
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    DEVICE_SERIAL_FIELD_NUMBER: _ClassVar[int]
    CURRENT_EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    RESUME_ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    REQUESTED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    request_id: str
    job_id: int
    host_id: str
    device_serial: str
    current_execution_epoch: int
    lease_fencing_token: int
    resume_attempt: int
    requested_at_unix_ms: int
    def __init__(self, request_id: _Optional[str] = ..., job_id: _Optional[int] = ..., host_id: _Optional[str] = ..., device_serial: _Optional[str] = ..., current_execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ..., resume_attempt: _Optional[int] = ..., requested_at_unix_ms: _Optional[int] = ...) -> None: ...

class JobResumeResponse(_message.Message):
    __slots__ = ("request_id", "job_id", "granted", "granted_execution_epoch", "lease_fencing_token", "reject_reason", "responded_at_unix_ms")
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    GRANTED_FIELD_NUMBER: _ClassVar[int]
    GRANTED_EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    REJECT_REASON_FIELD_NUMBER: _ClassVar[int]
    RESPONDED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    request_id: str
    job_id: int
    granted: bool
    granted_execution_epoch: int
    lease_fencing_token: int
    reject_reason: str
    responded_at_unix_ms: int
    def __init__(self, request_id: _Optional[str] = ..., job_id: _Optional[int] = ..., granted: bool = ..., granted_execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ..., reject_reason: _Optional[str] = ..., responded_at_unix_ms: _Optional[int] = ...) -> None: ...

class JobCompletionReport(_message.Message):
    __slots__ = ("completion_id", "plan_run_id", "root_plan_run_id", "job_id", "host_id", "device_serial", "execution_epoch", "lease_fencing_token", "terminal_status", "termination_reason", "terminal_payload_digest", "teardown_status", "disarm_results", "log_stream_final_seq", "log_occurrence_count", "log_stream_complete", "has_launch_receipt", "metrics_json", "completed_at_unix_ms")
    COMPLETION_ID_FIELD_NUMBER: _ClassVar[int]
    PLAN_RUN_ID_FIELD_NUMBER: _ClassVar[int]
    ROOT_PLAN_RUN_ID_FIELD_NUMBER: _ClassVar[int]
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    DEVICE_SERIAL_FIELD_NUMBER: _ClassVar[int]
    EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    TERMINAL_STATUS_FIELD_NUMBER: _ClassVar[int]
    TERMINATION_REASON_FIELD_NUMBER: _ClassVar[int]
    TERMINAL_PAYLOAD_DIGEST_FIELD_NUMBER: _ClassVar[int]
    TEARDOWN_STATUS_FIELD_NUMBER: _ClassVar[int]
    DISARM_RESULTS_FIELD_NUMBER: _ClassVar[int]
    LOG_STREAM_FINAL_SEQ_FIELD_NUMBER: _ClassVar[int]
    LOG_OCCURRENCE_COUNT_FIELD_NUMBER: _ClassVar[int]
    LOG_STREAM_COMPLETE_FIELD_NUMBER: _ClassVar[int]
    HAS_LAUNCH_RECEIPT_FIELD_NUMBER: _ClassVar[int]
    METRICS_JSON_FIELD_NUMBER: _ClassVar[int]
    COMPLETED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    completion_id: str
    plan_run_id: int
    root_plan_run_id: int
    job_id: int
    host_id: str
    device_serial: str
    execution_epoch: int
    lease_fencing_token: int
    terminal_status: JobTerminalStatus
    termination_reason: str
    terminal_payload_digest: str
    teardown_status: str
    disarm_results: _containers.RepeatedCompositeFieldContainer[FamilyDisarmResult]
    log_stream_final_seq: int
    log_occurrence_count: int
    log_stream_complete: bool
    has_launch_receipt: bool
    metrics_json: str
    completed_at_unix_ms: int
    def __init__(self, completion_id: _Optional[str] = ..., plan_run_id: _Optional[int] = ..., root_plan_run_id: _Optional[int] = ..., job_id: _Optional[int] = ..., host_id: _Optional[str] = ..., device_serial: _Optional[str] = ..., execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ..., terminal_status: _Optional[_Union[JobTerminalStatus, str]] = ..., termination_reason: _Optional[str] = ..., terminal_payload_digest: _Optional[str] = ..., teardown_status: _Optional[str] = ..., disarm_results: _Optional[_Iterable[_Union[FamilyDisarmResult, _Mapping]]] = ..., log_stream_final_seq: _Optional[int] = ..., log_occurrence_count: _Optional[int] = ..., log_stream_complete: bool = ..., has_launch_receipt: bool = ..., metrics_json: _Optional[str] = ..., completed_at_unix_ms: _Optional[int] = ...) -> None: ...

class JobCompletionAck(_message.Message):
    __slots__ = ("completion_id", "job_id", "execution_epoch", "lease_fencing_token", "ack_status", "lease_disposition", "opened_debt_families", "detail", "acked_at_unix_ms")
    COMPLETION_ID_FIELD_NUMBER: _ClassVar[int]
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    ACK_STATUS_FIELD_NUMBER: _ClassVar[int]
    LEASE_DISPOSITION_FIELD_NUMBER: _ClassVar[int]
    OPENED_DEBT_FAMILIES_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    ACKED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    completion_id: str
    job_id: int
    execution_epoch: int
    lease_fencing_token: int
    ack_status: TerminalAckStatus
    lease_disposition: str
    opened_debt_families: _containers.RepeatedScalarFieldContainer[str]
    detail: str
    acked_at_unix_ms: int
    def __init__(self, completion_id: _Optional[str] = ..., job_id: _Optional[int] = ..., execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ..., ack_status: _Optional[_Union[TerminalAckStatus, str]] = ..., lease_disposition: _Optional[str] = ..., opened_debt_families: _Optional[_Iterable[str]] = ..., detail: _Optional[str] = ..., acked_at_unix_ms: _Optional[int] = ...) -> None: ...

class CollectorHealthReport(_message.Message):
    __slots__ = ("job_id", "host_id", "device_serial", "platform", "status", "detail", "baseline_frozen_at_unix_ms", "last_poll_ok_unix_ms", "execution_epoch", "lease_fencing_token", "stream_seq")
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    DEVICE_SERIAL_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    BASELINE_FROZEN_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    LAST_POLL_OK_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    STREAM_SEQ_FIELD_NUMBER: _ClassVar[int]
    job_id: int
    host_id: str
    device_serial: str
    platform: DevicePlatform
    status: CollectorHealthStatus
    detail: str
    baseline_frozen_at_unix_ms: int
    last_poll_ok_unix_ms: int
    execution_epoch: int
    lease_fencing_token: int
    stream_seq: int
    def __init__(self, job_id: _Optional[int] = ..., host_id: _Optional[str] = ..., device_serial: _Optional[str] = ..., platform: _Optional[_Union[DevicePlatform, str]] = ..., status: _Optional[_Union[CollectorHealthStatus, str]] = ..., detail: _Optional[str] = ..., baseline_frozen_at_unix_ms: _Optional[int] = ..., last_poll_ok_unix_ms: _Optional[int] = ..., execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ..., stream_seq: _Optional[int] = ...) -> None: ...

class LogOccurrenceSummary(_message.Message):
    __slots__ = ("event_id", "plan_run_id", "root_plan_run_id", "job_id", "host_id", "device_serial", "platform", "build_version", "occurrence_key", "issue_signature", "risk_level", "event_dir_name", "summary_excerpt", "occurred_at_unix_ms", "collector_health", "execution_epoch", "lease_fencing_token", "stream_seq")
    EVENT_ID_FIELD_NUMBER: _ClassVar[int]
    PLAN_RUN_ID_FIELD_NUMBER: _ClassVar[int]
    ROOT_PLAN_RUN_ID_FIELD_NUMBER: _ClassVar[int]
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    DEVICE_SERIAL_FIELD_NUMBER: _ClassVar[int]
    PLATFORM_FIELD_NUMBER: _ClassVar[int]
    BUILD_VERSION_FIELD_NUMBER: _ClassVar[int]
    OCCURRENCE_KEY_FIELD_NUMBER: _ClassVar[int]
    ISSUE_SIGNATURE_FIELD_NUMBER: _ClassVar[int]
    RISK_LEVEL_FIELD_NUMBER: _ClassVar[int]
    EVENT_DIR_NAME_FIELD_NUMBER: _ClassVar[int]
    SUMMARY_EXCERPT_FIELD_NUMBER: _ClassVar[int]
    OCCURRED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    COLLECTOR_HEALTH_FIELD_NUMBER: _ClassVar[int]
    EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    STREAM_SEQ_FIELD_NUMBER: _ClassVar[int]
    event_id: str
    plan_run_id: int
    root_plan_run_id: int
    job_id: int
    host_id: str
    device_serial: str
    platform: DevicePlatform
    build_version: str
    occurrence_key: str
    issue_signature: str
    risk_level: RiskLevel
    event_dir_name: str
    summary_excerpt: str
    occurred_at_unix_ms: int
    collector_health: CollectorHealthStatus
    execution_epoch: int
    lease_fencing_token: int
    stream_seq: int
    def __init__(self, event_id: _Optional[str] = ..., plan_run_id: _Optional[int] = ..., root_plan_run_id: _Optional[int] = ..., job_id: _Optional[int] = ..., host_id: _Optional[str] = ..., device_serial: _Optional[str] = ..., platform: _Optional[_Union[DevicePlatform, str]] = ..., build_version: _Optional[str] = ..., occurrence_key: _Optional[str] = ..., issue_signature: _Optional[str] = ..., risk_level: _Optional[_Union[RiskLevel, str]] = ..., event_dir_name: _Optional[str] = ..., summary_excerpt: _Optional[str] = ..., occurred_at_unix_ms: _Optional[int] = ..., collector_health: _Optional[_Union[CollectorHealthStatus, str]] = ..., execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ..., stream_seq: _Optional[int] = ...) -> None: ...

class RepresentativeUploadGrant(_message.Message):
    __slots__ = ("grant_id", "occurrence_key", "issue_signature", "host_id", "device_serial", "bucket", "object_key", "presigned_put_url", "expires_at_unix_ms", "max_bytes", "execution_epoch", "lease_fencing_token")
    GRANT_ID_FIELD_NUMBER: _ClassVar[int]
    OCCURRENCE_KEY_FIELD_NUMBER: _ClassVar[int]
    ISSUE_SIGNATURE_FIELD_NUMBER: _ClassVar[int]
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    DEVICE_SERIAL_FIELD_NUMBER: _ClassVar[int]
    BUCKET_FIELD_NUMBER: _ClassVar[int]
    OBJECT_KEY_FIELD_NUMBER: _ClassVar[int]
    PRESIGNED_PUT_URL_FIELD_NUMBER: _ClassVar[int]
    EXPIRES_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    MAX_BYTES_FIELD_NUMBER: _ClassVar[int]
    EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    grant_id: str
    occurrence_key: str
    issue_signature: str
    host_id: str
    device_serial: str
    bucket: str
    object_key: str
    presigned_put_url: str
    expires_at_unix_ms: int
    max_bytes: int
    execution_epoch: int
    lease_fencing_token: int
    def __init__(self, grant_id: _Optional[str] = ..., occurrence_key: _Optional[str] = ..., issue_signature: _Optional[str] = ..., host_id: _Optional[str] = ..., device_serial: _Optional[str] = ..., bucket: _Optional[str] = ..., object_key: _Optional[str] = ..., presigned_put_url: _Optional[str] = ..., expires_at_unix_ms: _Optional[int] = ..., max_bytes: _Optional[int] = ..., execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ...) -> None: ...

class RepresentativeUploadReceipt(_message.Message):
    __slots__ = ("grant_id", "occurrence_key", "object_key", "sha256", "size_bytes", "zstd_verified", "uploaded_at_unix_ms", "error_message", "execution_epoch", "lease_fencing_token")
    GRANT_ID_FIELD_NUMBER: _ClassVar[int]
    OCCURRENCE_KEY_FIELD_NUMBER: _ClassVar[int]
    OBJECT_KEY_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    ZSTD_VERIFIED_FIELD_NUMBER: _ClassVar[int]
    UPLOADED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    ERROR_MESSAGE_FIELD_NUMBER: _ClassVar[int]
    EXECUTION_EPOCH_FIELD_NUMBER: _ClassVar[int]
    LEASE_FENCING_TOKEN_FIELD_NUMBER: _ClassVar[int]
    grant_id: str
    occurrence_key: str
    object_key: str
    sha256: str
    size_bytes: int
    zstd_verified: bool
    uploaded_at_unix_ms: int
    error_message: str
    execution_epoch: int
    lease_fencing_token: int
    def __init__(self, grant_id: _Optional[str] = ..., occurrence_key: _Optional[str] = ..., object_key: _Optional[str] = ..., sha256: _Optional[str] = ..., size_bytes: _Optional[int] = ..., zstd_verified: bool = ..., uploaded_at_unix_ms: _Optional[int] = ..., error_message: _Optional[str] = ..., execution_epoch: _Optional[int] = ..., lease_fencing_token: _Optional[int] = ...) -> None: ...

class AgentReleaseNotice(_message.Message):
    __slots__ = ("release_id", "target_version", "component", "presigned_download_url", "sha256", "health_window_seconds", "published_at_unix_ms")
    RELEASE_ID_FIELD_NUMBER: _ClassVar[int]
    TARGET_VERSION_FIELD_NUMBER: _ClassVar[int]
    COMPONENT_FIELD_NUMBER: _ClassVar[int]
    PRESIGNED_DOWNLOAD_URL_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    HEALTH_WINDOW_SECONDS_FIELD_NUMBER: _ClassVar[int]
    PUBLISHED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    release_id: str
    target_version: str
    component: str
    presigned_download_url: str
    sha256: str
    health_window_seconds: int
    published_at_unix_ms: int
    def __init__(self, release_id: _Optional[str] = ..., target_version: _Optional[str] = ..., component: _Optional[str] = ..., presigned_download_url: _Optional[str] = ..., sha256: _Optional[str] = ..., health_window_seconds: _Optional[int] = ..., published_at_unix_ms: _Optional[int] = ...) -> None: ...

class AgentReleaseResult(_message.Message):
    __slots__ = ("release_id", "host_id", "component", "previous_version", "current_version", "rolled_back", "detail", "reported_at_unix_ms")
    RELEASE_ID_FIELD_NUMBER: _ClassVar[int]
    HOST_ID_FIELD_NUMBER: _ClassVar[int]
    COMPONENT_FIELD_NUMBER: _ClassVar[int]
    PREVIOUS_VERSION_FIELD_NUMBER: _ClassVar[int]
    CURRENT_VERSION_FIELD_NUMBER: _ClassVar[int]
    ROLLED_BACK_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    REPORTED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    release_id: str
    host_id: str
    component: str
    previous_version: str
    current_version: str
    rolled_back: bool
    detail: str
    reported_at_unix_ms: int
    def __init__(self, release_id: _Optional[str] = ..., host_id: _Optional[str] = ..., component: _Optional[str] = ..., previous_version: _Optional[str] = ..., current_version: _Optional[str] = ..., rolled_back: bool = ..., detail: _Optional[str] = ..., reported_at_unix_ms: _Optional[int] = ...) -> None: ...

class Envelope(_message.Message):
    __slots__ = ("schema_version", "trace_id", "emitted_at_unix_ms", "host_register_request", "host_register_response", "host_capabilities", "host_telemetry", "device_telemetry", "stage_dispatch", "launch_receipt", "stage_progress", "abort_command", "job_resume_request", "job_resume_response", "job_completion_report", "job_completion_ack", "collector_health", "log_occurrence_summary", "representative_upload_grant", "representative_upload_receipt", "agent_release_notice", "agent_release_result")
    SCHEMA_VERSION_FIELD_NUMBER: _ClassVar[int]
    TRACE_ID_FIELD_NUMBER: _ClassVar[int]
    EMITTED_AT_UNIX_MS_FIELD_NUMBER: _ClassVar[int]
    HOST_REGISTER_REQUEST_FIELD_NUMBER: _ClassVar[int]
    HOST_REGISTER_RESPONSE_FIELD_NUMBER: _ClassVar[int]
    HOST_CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    HOST_TELEMETRY_FIELD_NUMBER: _ClassVar[int]
    DEVICE_TELEMETRY_FIELD_NUMBER: _ClassVar[int]
    STAGE_DISPATCH_FIELD_NUMBER: _ClassVar[int]
    LAUNCH_RECEIPT_FIELD_NUMBER: _ClassVar[int]
    STAGE_PROGRESS_FIELD_NUMBER: _ClassVar[int]
    ABORT_COMMAND_FIELD_NUMBER: _ClassVar[int]
    JOB_RESUME_REQUEST_FIELD_NUMBER: _ClassVar[int]
    JOB_RESUME_RESPONSE_FIELD_NUMBER: _ClassVar[int]
    JOB_COMPLETION_REPORT_FIELD_NUMBER: _ClassVar[int]
    JOB_COMPLETION_ACK_FIELD_NUMBER: _ClassVar[int]
    COLLECTOR_HEALTH_FIELD_NUMBER: _ClassVar[int]
    LOG_OCCURRENCE_SUMMARY_FIELD_NUMBER: _ClassVar[int]
    REPRESENTATIVE_UPLOAD_GRANT_FIELD_NUMBER: _ClassVar[int]
    REPRESENTATIVE_UPLOAD_RECEIPT_FIELD_NUMBER: _ClassVar[int]
    AGENT_RELEASE_NOTICE_FIELD_NUMBER: _ClassVar[int]
    AGENT_RELEASE_RESULT_FIELD_NUMBER: _ClassVar[int]
    schema_version: int
    trace_id: str
    emitted_at_unix_ms: int
    host_register_request: HostRegisterRequest
    host_register_response: HostRegisterResponse
    host_capabilities: HostCapabilitiesSnapshot
    host_telemetry: HostTelemetrySnapshot
    device_telemetry: DeviceTelemetryDelta
    stage_dispatch: StageDispatchCommand
    launch_receipt: LaunchReceipt
    stage_progress: StageProgressEvent
    abort_command: AbortCommand
    job_resume_request: JobResumeRequest
    job_resume_response: JobResumeResponse
    job_completion_report: JobCompletionReport
    job_completion_ack: JobCompletionAck
    collector_health: CollectorHealthReport
    log_occurrence_summary: LogOccurrenceSummary
    representative_upload_grant: RepresentativeUploadGrant
    representative_upload_receipt: RepresentativeUploadReceipt
    agent_release_notice: AgentReleaseNotice
    agent_release_result: AgentReleaseResult
    def __init__(self, schema_version: _Optional[int] = ..., trace_id: _Optional[str] = ..., emitted_at_unix_ms: _Optional[int] = ..., host_register_request: _Optional[_Union[HostRegisterRequest, _Mapping]] = ..., host_register_response: _Optional[_Union[HostRegisterResponse, _Mapping]] = ..., host_capabilities: _Optional[_Union[HostCapabilitiesSnapshot, _Mapping]] = ..., host_telemetry: _Optional[_Union[HostTelemetrySnapshot, _Mapping]] = ..., device_telemetry: _Optional[_Union[DeviceTelemetryDelta, _Mapping]] = ..., stage_dispatch: _Optional[_Union[StageDispatchCommand, _Mapping]] = ..., launch_receipt: _Optional[_Union[LaunchReceipt, _Mapping]] = ..., stage_progress: _Optional[_Union[StageProgressEvent, _Mapping]] = ..., abort_command: _Optional[_Union[AbortCommand, _Mapping]] = ..., job_resume_request: _Optional[_Union[JobResumeRequest, _Mapping]] = ..., job_resume_response: _Optional[_Union[JobResumeResponse, _Mapping]] = ..., job_completion_report: _Optional[_Union[JobCompletionReport, _Mapping]] = ..., job_completion_ack: _Optional[_Union[JobCompletionAck, _Mapping]] = ..., collector_health: _Optional[_Union[CollectorHealthReport, _Mapping]] = ..., log_occurrence_summary: _Optional[_Union[LogOccurrenceSummary, _Mapping]] = ..., representative_upload_grant: _Optional[_Union[RepresentativeUploadGrant, _Mapping]] = ..., representative_upload_receipt: _Optional[_Union[RepresentativeUploadReceipt, _Mapping]] = ..., agent_release_notice: _Optional[_Union[AgentReleaseNotice, _Mapping]] = ..., agent_release_result: _Optional[_Union[AgentReleaseResult, _Mapping]] = ...) -> None: ...
