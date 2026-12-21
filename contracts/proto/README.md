# V2 Cross-Language Protobuf Contracts (`contracts/proto/`)

本目录存放控制面（Python）与 V2 Go Agent 之间的唯一线上 Wire 契约（[ADR-0075](../../docs/adr/ADR-0075-v2-go-agent-and-privilege-runtime.md) D5）。

## 文件说明

- `agent_v2.proto`：覆盖主机身份与能力声明、NATS KV 遥测、六阶段调度与 `LaunchReceipt`、分级 `force` 中止、4B 单轨实时日志漏斗与代表证据上传，以及 Pull 原子自更新。
- `buf.yaml` / `buf.gen.yaml`：Protobuf lint、破坏性变更检查与多语言生成配置。

## 重新生成与漂移检查

```bash
# 同步生成 Python（backend/core/proto_v2/）与 Go（agent-go/internal/proto/v2/）绑定与摘要清单
.venv/bin/python tools/dev/gen_proto_v2.py

# 漂移检查（供本地与 CI proto-drift 门禁调用，纯标准库校验 Python + Go 字段级零漂移）
.venv/bin/python tools/dev/gen_proto_v2.py --check
```

- 实施者不得手工修改 `backend/core/proto_v2/agent_v2_pb2.py`、`agent_v2_pb2.pyi` 或 `agent-go/internal/proto/v2/agent_v2.pb.go`。
