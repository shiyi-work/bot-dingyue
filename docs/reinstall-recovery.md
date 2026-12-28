# bot-dingyue 重装与恢复指南

本指南用于恢复本地开发环境。Git 只保留已提交的项目文件。抹盘前务必在另一台设备、外接磁盘或可信的加密存储上验证代码和数据均能恢复。

## 重装前

1. 运行 `git status --short --branch`、`git worktree list` 和 `git remote -v`，登记各工作树的改动。核对组织仓库为 `upstream` 后，执行 `git fetch upstream main --tags` 和 `git log --oneline upstream/main..HEAD`。另存未提交改动和未跟踪文件，逐个核对未合并分支。
2. 在项目仓库中执行以下命令，将输出保存在仓库外。先运行 `git bundle create /安全的备份位置/bot-dingyue.bundle --all`，再执行 `git bundle verify /安全的备份位置/bot-dingyue.bundle` 与 `shasum -a 256 /安全的备份位置/bot-dingyue.bundle`。在独立介质上复算摘要，尝试克隆。按机密材料保管历史归档。
3. 单独加密备份 `.env`、`.runtime-connections.json`、部署配置与必要凭据。保留原 `CONFIG_ENCRYPTION_KEY`，未显式设置时必须保留用于派生密钥的原 `SECRET_KEY`。检查数据库和 Redis 的实际连接目标，记录程序版本、联网许可、已启用机器人和待发队列。不要将凭据、会话或数据库提交到 Git。
4. 按[停写和配对备份](managed-deployment.md#停写和配对备份)停止所有实例、任务和外部写入，等待在途请求结束。同一恢复点备份 SQLite 或 MySQL 和对应的持久 Redis，记录库号、`TRON_REDIS_PREFIX`、备份编号与校验值。SQLite 用一致性备份接口，避免遗漏 WAL。恢复到独立空库并检查完整性、外键、余额、订单、订阅、库存、扫描游标及通知租约。对账无误后再安排重装。
5. 从独立设备确认备份可用、GitHub 登录和双因素恢复方式可用。其他项目及个人文件另行备份。

## 恢复代码

准备 Git、Python 3.12、uv、Node.js 22.22.0 和 pnpm 10.33.0。下面的命令用于空目录。两个仓库独立，主线来自组织仓库。

```bash
git clone --origin upstream https://github.com/shiyi-work/bot-dingyue.git
cd bot-dingyue
git remote add origin https://github.com/shiyi-log/bot-dingyue.git
git fetch origin main --tags
git remote -v
git rev-parse HEAD upstream/main origin/main
```

若通过备份恢复，在空目录运行 `git clone /安全的备份位置/bot-dingyue.bundle bot-dingyue`，再用 `git bundle list-heads /安全的备份位置/bot-dingyue.bundle` 核对备份中的其他引用。此时 `origin` 指向备份文件，联网后先核对来源，再将其改名为 `backup`，按上方地址添加 `upstream`、`origin` 并获取分支和标签。分叉或标签冲突时保留两边记录，不强制覆盖。

首次验证旧数据时先检出备份对应的提交，并使用该版本的锁文件。升级需另行核对[版本记录](version-record.md)和[维护及回退步骤](managed-deployment.md#订阅平台维护升级与回退)。

```bash
uv sync --locked --python 3.12
pnpm --dir frontend install --frozen-lockfile
```

使用 MySQL 时按 [MySQL 配置](../README.md#mysql-配置)安装客户端依赖并执行 `uv sync --locked --extra mysql`。

## 离线复核与恢复运行

完整启动器 `run.py`、`scripts/start-dev.sh` 和 Compose 默认联网，独立 `manage.py` 命令默认离线。**数据库已保存的许可优先于进程环境、`.env` 和启动默认值。** 恢复旧库时先隔离业务出站网络，保持后台进程停止。在恢复用终端中显式关闭以下八项，另行核对 Telegram 手动登录与会话检查。该项未保存时继承个人账号网络开关。

```bash
export ENABLE_TELEGRAM_NETWORK=0 ENABLE_TELEGRAM_ACCOUNT_NETWORK=0
export ENABLE_TRON_NETWORK=0 ENABLE_BARK_NETWORK=0
export ENABLE_PRIVATE_NOTICE_NETWORK=0 ENABLE_AWS_LIGHTSAIL_NETWORK=0
export ENABLE_USDT_PRICE_NETWORK=0 ENABLE_PRICE_888_NETWORK=0
```

1. 在空目录中按原配置恢复密钥和连接文件，限制凭据文件权限为 `0600`。确认环境中没有指向生产库的覆盖值。还原成对的数据库与 Redis，沿用原前缀。核对实际路径，尤其是 `SQLITE_NAME` 和本机调试身份使用的绝对路径。不要在未恢复旧库时运行启动器自动迁移。
2. 使用匹配版本在副本上运行 `uv run --no-sync python manage.py check --database default` 和 `uv run --no-sync python manage.py showmigrations`。复核密文可读及配对备份的对账基线。只有新库或已确认的升级才执行迁移。新建持久存储参照 [Redis 存储与缓存](../README.md#redis-存储与缓存)，不要用重新导入代替恢复历史 Redis。
3. 自动化回归另用无真实配置的独立检出，执行[测试计划](test-plan.md#环境与执行入口)，不要对恢复的业务库跑测试。确认本机调试身份、网络许可及任务范围符合原意后再开放出站网络。此前的 export 只影响当前终端，需持续关闭的项目应保留显式关闭配置。
4. 运行 [本地启动](../README.md#本地启动) 前确认没有其他实例在消费同一队列。前端首选 2000，后端首选 2001，冲突时在 2000–2020 内选择空闲端口。启动后核对监督进程、扫块游标和积压投递。发现异常时先停写，保留日志和备份，按共同恢复点回退。
