# Summary

- 变更内容：
- 动机 / 关联 Issue：

## 合并风险

- 门型：`双向门（可低成本回滚）` / `单向门（含 DB 迁移、不可变发布单元或协议破坏）`
- 爆炸半径：
- 回滚路径 / 限制：

## 测试

- [ ] Agent tests（`python scripts/run_pytest.py backend/agent/tests/ -q`）
- [ ] 前端 type-check / vitest / build（如涉及前端）
- [ ] Backend tests（PG 可用时；跑容器/testcontainers，不连生产库）
- [ ] 根目录 `tests/`（如涉及仓库级契约）

## 文档

- [ ] 涉及协议 / 状态机变更时更新 `docs/design/07-execution-protocol.md`
- [ ] 涉及 env / 部署 / 验收时同步对应文档
- [ ] 新功能按 `PRD/Epic → ADR → design/ → acceptance/` 更新对应验收矩阵（如适用；不适用时说明原因）
- [ ] 改动契约类文档或 SOP 时，新写或改动的句子已按 `docs/development/writing-conventions.md` §5 自查（术语 / 强度词 / SOP 步骤；不适用时留空）

## 注意事项

- 不要直接 push main；auto-merge 已开启，不要手动点 Merge。
- 敏感文件（`.env.backend`、`backend/.env`、`hosts.ini` 等）不得进入 diff。
