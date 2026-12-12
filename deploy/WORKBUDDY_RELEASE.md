# WorkBuddy 小型服务器发布与回滚

现有 WorkBuddy 站点使用 `sub2api-release`。普通应用发布只切换 `sub2api`。给现有数据库和 Redis 容器启用日志轮转需要独立维护窗口。首次安装普通版 Sub2API 请看 [部署说明](README.md)。

## 现有站点

在有发布脚本的分支上执行。将示例中的 `HOST` 换成已核验的 SSH 别名，`REF` 指向本地已获取、已审查的完整 Git 提交。构建工具只读取该次提交。发布前检查提交是否包含目标功能，并把源码提交保存在远端仓库。

```sh
HOST=my-server
ssh "$HOST" /usr/local/sbin/sub2api-release status
ssh "$HOST" /usr/local/sbin/sub2api-release rehearse
```

`rehearse` 从当前应用读取程序和定价文件，创建临时镜像，在禁网、只读容器内校验 SHA-256 和版本，再执行 Compose 预演。结束时移除临时标签和构建目录。生产镜像、数据库和已运行容器保持原状。

### 构建并预演新版本

Mac 需要 Git、Node.js、pnpm 9、满足目标提交 go.mod 的 Go 工具链和 Python 3。选一个未使用过的版本号。下面以已包含 GPT-6.3 的提交为例。

```sh
REF=$(git rev-parse 'workbuddy-gpt63-20261212^{commit}')
VERSION=0.2.18-workbuddy.25
BUNDLE="$HOME/$VERSION.tar.gz"
deploy/build-release.sh "$VERSION" "$REF" "$BUNDLE"
ssh -T "$HOST" /usr/local/sbin/sub2api-release verify < "$BUNDLE"
```

本地临时目录内完成前端构建和 Linux amd64 交叉编译。传输包只含程序、定价文件和带校验和的构建清单。只使用受信任的包，校验和用于验证完整性，无法证明构建者身份。

### 发布与回滚

确认预演通过、数据库迁移与上一版兼容，并选择可以短暂中断应用的时间。使用同一个包执行发布。

```sh
ssh -T "$HOST" /usr/local/sbin/sub2api-release deploy --apply < "$BUNDLE"
ssh "$HOST" /usr/local/sbin/sub2api-release status
```

检查输出中的 `live_matches`、`health`、`previous` 和磁盘余量。另行检查自己的公网入口和业务请求。确认版本后可为已发布的 Git 提交创建版本标签。

```sh
ssh "$HOST" /usr/local/sbin/sub2api-release rollback
# 需要切回上一版时才执行下一行
ssh "$HOST" /usr/local/sbin/sub2api-release rollback --apply
```

回滚只切换应用版本。数据库迁移需单独评估。历史目录中的一次性脚本绑定旧镜像 ID，后续统一使用这里的命令。

## 下次维护时开启日志轮转

```sh
ssh "$HOST" /usr/local/sbin/sub2api-release logs
# 仅在允许重建应用、PostgreSQL 和 Redis 的维护窗口执行
ssh "$HOST" /usr/local/sbin/sub2api-release logs --apply
ssh "$HOST" /usr/local/sbin/sub2api-release status
```

预演生成私有的 `logging.next.json` 并检查合并后的配置、镜像 ID 和数据卷。正式生效后，三个服务的 Docker 标准输出日志均使用 `json-file`，每个文件 10 MiB，最多三个文件。确认 `logging_active` 为 `true`。应用自己的文件日志由 `log.rotation` 单独控制。

## 空间与故障处理

- 固定运行环境按 SHA-256 锁定。每个发布镜像只追加一层程序和定价文件，镜像上限为 700,000,000 字节。若运行依赖变化，先单独审核新的基础镜像。服务器走 Docker save/load，跳过 BuildKit 构建缓存。
- 每次成功发布保留当前版本和上一版本。工具只清理自己登记、ID 仍匹配且未被容器或 Compose 引用的过期标签。基础镜像、其他环境和数据卷不参与回收。用 `cleanup` 查看待处理标签，`cleanup --apply` 重试。
- 正式变更前检查在途请求，并生成 PostgreSQL 自定义格式备份，完成全量读取验证。默认保留最近 7 份工具生成的备份，已有手动备份单独管理。备份与状态位于服务器 `/opt/sub2api-release/`，该目录仅 root 可读。异地容灾另行管理。
- `status` 按可用空间计算使用率，达到 70% 输出 `warning`，达到 85% 输出 `critical`。打包和备份前检查至少 2 GiB 空间。阈值在命令运行时检查，未安装定时任务。
- 切换失败会尝试恢复原 Compose 覆盖文件和原镜像。若 `pending_recovery` 为真，核对当前镜像、配置和操作记录后执行 `recover --apply`。遇到外部修改应先查明原因。避免手动修改状态文件或直接删除容器存储目录。

## 安装或升级工具

部署对象为现有三服务 Compose 站点，Linux amd64、Docker Engine 29 的 OCI 镜像存储、Compose v2+、Python 3.11+，支持 `docker compose --dry-run`。配置目录为 `/opt/sub2api`，包含 `docker-compose.yml` 和 JSON 格式的 `docker-compose.override.yml`，服务名为 `sub2api`、`db`、`redis`。应用和数据库容器名分别为 `sub2api`、`sub2api-db`。发布账户需有管理该站点的 root 权限。

```sh
deploy/install-release.sh "$HOST"
```

安装程序将两个 Python 模块打包成可执行文件并校验传输哈希。更新时保留已有登记状态。仅首次初始化时，在服务器上提供独立核验过的本地基础镜像、完整摘要、上一版标签和现有站点的只读排空探针。探针须由 root 持有，输出含 `observed_quiet` 布尔值及 `counts` 计数字典的 JSON。工具会固定其哈希并连续三次检查无在途请求。

```sh
/usr/local/sbin/sub2api-release init \
  --runtime "$RUNTIME_TAG" --runtime-id "$RUNTIME_SHA256" \
  --previous "$ROLLBACK_TAG" --probe /opt/sub2api-release/probe.py --keep-backups 7
```

基础镜像、当前版和回滚版必须是三个独立镜像。初始化允许两个已精简的版本在基础镜像上各增加 1 至 3 层，后续发布严格只增加一层。不要将上一版应用镜像当作运行环境。
