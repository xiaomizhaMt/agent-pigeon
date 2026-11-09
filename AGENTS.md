# 协同开发约定

开始工作前阅读 `CONTRIBUTING.md` 和 `docs/development.md`。

Codex「fix」承接的代码检查和修复，必须遵循 `docs/development.md` 的“fix 协同修复流程”：

1. Codex「fix」与 Claude「check fix」共同检查。
2. Claude「check fix」出具修改方案，由 Codex 审核。
3. Codex 认可方案后实施修改并做必要验证。
4. Codex 把修改交给 Claude「check fix」复查；有问题则修正后再次复查。
5. Claude 明确复查通过后，Codex 才应用上线，并核对实际运行结果。
6. Codex 将最终结果同步给发出修复请求的原对话。

接手时记录原请求对话的真实名称和稳定 ID，供最终回报使用。协作消息中的展示链接不能代替真实来源身份。
交接材料应标明方案、实际改动、验证结果、Claude 复查结论及上线状态；未完成的环节如实说明。
本流程内已获授权的协作和上线不重复索要批准；Git 提交、推送及超出原任务范围的操作依用户另行指示执行。
