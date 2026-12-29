# bot-dingyue 独立发布

[组织仓库](https://github.com/shiyi-work/bot-dingyue)发布 GitHub 正式版，随后同步到[个人仓库](https://github.com/shiyi-log/bot-dingyue)。工作流文件沿用 `fuwu-release.yml`，仅写 GitHub 的标签、Release 和附件。本流程不写入 Fuwu，不切换线上服务。原项目 `shiyi-work/bot` 的发布记录、下载渠道和凭据不参与本项目发布。

## 准备候选

1. 以组织 `main` 为基线开发。核对 `pyproject.toml` 和 `uv.lock` 的版本，更新 `CHANGELOG.md` 与 `docs/version-record.md`，运行本地测试。
2. 两个仓库相互独立。向个人仓库推送功能分支后，将同一候选提交推送到组织仓库的同名功能分支，核对两个分支的完整 SHA 相同。从组织功能分支向组织 `main` 提交 PR。
3. 完成独立 Codex 审查、PR Agent 审查和组织 PR 的 CI 检查，再按分支保护规则合并。候选或基线有变更时重新核验。读取实际合并提交，确认组织 `main` 的 CI 通过，快进本地 `main`，清理已完整合入且没有其他用途的功能分支。

## 发布和核验

在[组织发行工作流](https://github.com/shiyi-work/bot-dingyue/actions/workflows/fuwu-release.yml)选择 `main`，输入与提交中 `pyproject.toml` 相符的三段单数字版本。发布 `v0.1.0` 时可运行以下命令。

```bash
gh workflow run fuwu-release.yml --repo shiyi-work/bot-dingyue --ref main -f version=0.1.0
```

核对工作流的提交 SHA 与获准发布的合并提交一致。工作流执行 Django、MySQL 和 Vben 检查，打包已测试的代码和同一提交的前端产物。发布任务核验标签、文件大小及 SHA-256，将草稿转为正式版并标记为 Latest。下载以下三个附件核对结果。

| 附件 | 核验内容 |
| --- | --- |
| `manifest.json` | 项目 `bot-dingyue`，仓库 `shiyi-work/bot-dingyue`，发行 ID `bot-dingyue-vX.Y.Z`，标签 `vX.Y.Z`，完整 Git 提交及 `assets.python` |
| `SHA256SUMS` | 对归档运行 `shasum -a 256 -c SHA256SUMS`，并比对清单记录的校验文件摘要 |
| `bot-dingyue-python-X.Y.Z.tar.gz` | 归档根目录 `bot-dingyue-X.Y.Z/`，含 Django 运行代码、迁移、`uv.lock` 和 `frontend-dist/` 中的 Vben 构建 |

组织发行核验通过后，将个人 `main` 安全快进至同一提交，同步原标签对象和正式版的标题、说明、Latest 状态及三个原始附件。个人镜像保留清单中的组织仓库身份。逐一比对本地及两端的提交、标签，并核对两份 Release 的每个附件大小和 SHA-256。

## 重试和回退

首次发布中断时优先重跑失败的发布任务，复用同一次通过验证的构建。已存在的同版草稿只上传缺失附件。标签指向不同提交、同名附件摘要不一致或已发布版本有冲突时保留现场。已发布内容需修复时通过新版本交付。应用和数据库的回退限制见[版本记录](version-record.md)。

## 本地验证

```bash
uv run --no-sync python -m unittest discover -s scripts -p 'test_*fuwu_release.py'
actionlint .github/workflows/ci.yml .github/workflows/fuwu-release.yml
```
