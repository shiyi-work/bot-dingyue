# bot-dingyue 独立发布

[组织仓库](https://github.com/shiyi-work/bot-dingyue)发布 GitHub 正式版，随后同步到[个人仓库](https://github.com/shiyi-log/bot-dingyue)。工作流文件沿用 `fuwu-release.yml`，正式发布仍在 GitHub 上创建标签、Release 和附件。本流程不写入 Fuwu，不切换线上服务。原项目 `shiyi-work/bot` 的发布记录、下载渠道和凭据不参与本项目发布。

正式附件仍由 GitHub Release 发布。临时交接使用新加坡区域 `ap-southeast-1` 的私有 Lightsail 桶。只有组织仓库从 `main` 手动发版时才允许申请 GitHub OIDC 临时凭据。普通 CI、个人镜像和本机开发都不访问发布桶。

## 准备候选

1. 以组织 `main` 为基线开发。核对 `pyproject.toml` 和 `uv.lock` 的版本，更新 `CHANGELOG.md` 与 `docs/version-record.md`，运行本地测试。
2. 两个仓库相互独立。向个人仓库推送功能分支后，将同一候选提交推送到组织仓库的同名功能分支，核对两个分支的完整 SHA 相同。从组织功能分支向组织 `main` 提交 PR。
3. 完成独立 Codex 审查、PR Agent 审查和组织 PR 的 CI 检查，解决阻断意见，再按分支保护规则合并。候选或基线有变更时重新核验。
4. 组织 `main` 每次更新后立即启动个人 `main` 同步，按个人仓库的保护规则完成检查后快进，保留组织的原始提交。出现分叉时停止同步。核对实际合并提交，快进本地 `main`，清理已完整合入且没有其他用途的功能分支。发版前确认组织 `main` 对应提交的 CI 已通过。

## 分支同步与制品交接前置条件

- 继续已有 PR 时先核对组织功能分支、个人同名分支和 PR 头提交。检查待发送的全部提交和文件。个人分支缺失时，获准推送后从已核实的候选提交创建。已有分支只允许快进。发现分叉或远端新增提交时先停下复核。
- 在组织仓库的 Actions **Secrets** 配置 `S3_ARTIFACT_BUCKET` 和 `S3_ARTIFACT_ROLE_ARN`，区域沿用 Actions **Variables** 的 `S3_ARTIFACT_REGION=ap-southeast-1`。为避免公开日志回显，原来的桶名与角色普通变量不再读取。按[可复用工作流的具名传递规则](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows)只传这两项，不配置 AWS 长期凭据。
- 桶名使用原始名称，不能加协议、目录、空格或换行。对桶名的 UTF-8 字节计算 SHA-256，应匹配 [transfer.py](../.github/actions/s3-artifact/transfer.py) 的 `BUCKET_SHA256`。切换目标须通过 PR 更新该值。区域、桶名、发行入口或附件不符时，预检会在换证前失败。
- 按[仓库的 OIDC 主体格式](https://docs.github.com/en/actions/reference/security/oidc)核对角色信任，限定组织仓库和 `main` 分支。启用不可变主体时，`sub` 包含组织和仓库的固定 ID。已绑定实例的整桶授权不能用于证明 GitHub 托管运行器有访问权。禁止复用实例凭据或配置长期密钥。
- 按 [Lightsail 对象接口](https://docs.aws.amazon.com/lightsail/latest/userguide/object-storage-s3-actions.html)核对版本控制、私有访问和角色权限。角色的对象权限限定在 `bot-dingyue/v1/<仓库数字 ID>/*`。发布会话只允许 `s3:GetObjectVersion` 读取指定版本。内联会话策略只能收窄已有权限。无需列桶、删除、分段或操作其他前缀。
- 按 [Lightsail 上传示例](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-uploading-files-to-a-bucket.html)在同一次条件写入中发送 `ACL=bucket-owner-full-control`。依据 [PutObject 所需权限](https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html)，角色与构建会话都将 `s3:PutObject`、`s3:PutObjectAcl` 限于 `StringEquals` 条件 `s3:x-amz-acl=bucket-owner-full-control`，打标签的 `s3:PutObjectTagging` 另列同一对象范围。角色只覆盖本项目发行文件路径，构建会话再限定至本次完整键。不单独改写 ACL，不允许公开访问。上传被拒绝时核对这两层策略与请求头，禁止放宽为任意 ACL。
- 所有项目共享容量。保留 `retention=7` 标签，请存储管理员核实七天保留和历史版本清理安排。标签本身不会删除数据，[版本控制](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-managing-bucket-object-versioning.html)保留的旧版本也占用空间，超出套餐可能产生[额外费用](https://aws.amazon.com/lightsail/pricing/)。本流程不改桶规则，不自行清理。由管理员核对可用的访问日志、CloudTrail 数据事件和 CloudWatch 容量告警，发布作业不读取共享审计数据。

### 临时交接

1. SQLite、MySQL 检查通过后才运行发行构建。Vben 验证和打包完成后，只接收 `RUNNER_TEMP/bot-dingyue-release` 中与版本和提交相符的三个附件。其他文件、子目录和链接会阻止上传。禁止放入原始配置、凭据、日志及未经批准的数据。
2. 每次构建只对下列完整键执行一次条件写入，携带 `If-None-Match: *`、对象校验和与提交元数据。拒绝旧的 `v1/` 根路径。对象键、[对象版本号](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html)和本地计算的 ZIP SHA-256 通过工作流输出交接。对象版本号缺失或为 `null` 时停止。

   ```text
   bot-dingyue/v1/<仓库数字 ID>/<运行 ID>/<构建尝试号>/bot-dingyue-release.zip
   ```
3. 只重试发布时，使用同一次运行原构建给出的完整键、版本号和摘要。下载时核对返回版本、提交、字节数和摘要，解压后再次验证三份附件，全部成功后才移入目标目录。记录运行编号、构建与发布尝试号、提交和验证结论。只保留脱敏证据。

## 发布和核验

[组织发行工作流](https://github.com/shiyi-work/bot-dingyue/actions/workflows/fuwu-release.yml)校验成功后会直接公开发布。仅在获准正式发行时选择 `main`，输入与 `pyproject.toml` 相符、尚未使用的三段单数字版本。不要用已发布版本试跑。

核对工作流的提交 SHA 与获准发布的合并提交一致。工作流执行 Django、MySQL 和 Vben 检查，打包已测试的代码和同一提交的前端产物。发布任务核验标签、文件大小及 SHA-256，将草稿转为正式版并标记为 Latest。下载以下三个附件核对结果。

| 附件 | 核验内容 |
| --- | --- |
| `manifest.json` | 项目 `bot-dingyue`，仓库 `shiyi-work/bot-dingyue`，发行 ID `bot-dingyue-vX.Y.Z`，标签 `vX.Y.Z`，完整 Git 提交及 `assets.python` |
| `SHA256SUMS` | 对归档运行 `shasum -a 256 -c SHA256SUMS`，并比对清单记录的校验文件摘要 |
| `bot-dingyue-python-X.Y.Z.tar.gz` | 归档根目录 `bot-dingyue-X.Y.Z/`，含 Django 运行代码、迁移、`uv.lock` 和 `frontend-dist/` 中的 Vben 构建 |

组织发行核验通过后，复核三方 `main` 的同步结果，再同步原标签对象和正式版的标题、说明、Latest 状态及三个原始附件。个人镜像保留清单中的组织仓库身份。确认三方标签均指向锁定的发行提交，并核对两份 Release 的每个附件大小和 SHA-256。`main` 可以领先发行标签。

## 重试和回退

同名对象已存在、写入结果未知、构建输出不全、校验不符或对象已过期时停止。不要猜测键、搜索其他对象或切换回旧桶。先核对原运行、Tag 和 Release 状态。下载失败时保留原目标，使用新的工作目录重试。若需回退，通过 PR 成对调整构建和发布任务，保留本项目顶层目录约束，不复用旧流程的输出。

首次发布中断时优先重跑失败的发布任务，复用同一次通过验证的构建。已存在的同版草稿只上传缺失附件。标签指向不同提交、同名附件摘要不一致或已发布版本有冲突时保留现场。已发布内容需修复时通过新版本交付。应用和数据库的回退限制见[版本记录](version-record.md)。

## 本地验证

`Django offline checks` 在生成临时密钥前用内存存储和临时目录运行传输测试。无需 AWS 凭据。普通 PR 跳过发行构建，离线测试无法验证真实 OIDC 换证及 S3 读写。

```bash
uv run --no-sync python -m unittest discover -s .github/actions/s3-artifact -p 'test_transfer.py' -v -b
uv run --no-sync python -m unittest discover -s scripts -p 'test_*fuwu_release.py'
actionlint .github/workflows/ci.yml .github/workflows/fuwu-release.yml
```
