# 设备改绑静默期 HTTP 用例墙钟漂移

Status: implemented
Class: bug-fix

## Decision

`test_just_powered_off_device_rejected` 不再依赖模块 import 时冻结的 `_NOW`，改为
`monkeypatch` `device_rebind._utcnow` 到固定时刻，并用同一时刻写 `last_seen`。

影响面：仅 `backend/tests/api/test_device_rebind.py`。生产 `_utcnow` 已标明供测试
固定；同文件 `TestQuietPeriod` 早已用 `now=` 注入，HTTP 层此前漏冻。

## Alternatives

- 把 `last_seen` 写成相对「用例执行时」的墙钟：不冻 `_utcnow`，仍可能与请求路径内
  两次读钟的微小漂移纠缠，且与既有 `_utcnow` 钩不一致。
- 放宽静默窗或改断言容忍 200：会削弱 B4 契约覆盖，拒绝。
- 只重跑 informational job、不修用例：全量套件 > QUIET_PERIOD 时几乎必红，噪音不消。

## Verification

- `scripts/run_pytest.py backend/tests/api/test_device_rebind.py -q`
- 门禁：`scripts/run_gates.py check:quick`

## Revisit

若其它 HTTP 用例仍用模块级 `_NOW` 表达「相对现在 N 秒」的静默/超时边界，按同样方式
冻 `_utcnow`；不必预先扫全仓。
