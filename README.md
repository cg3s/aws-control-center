# AWS Control Center

单管理员、自托管的 AWS 多账户控制台。只提供一套 React 管理界面与 `/api` 接口；旧 HTML、`/legacy`、旧实例操作接口和旧专用创建队列已移除。

## 功能

- **账户**：本地 AWS Profile、加密 Access Key、AssumeRole；支持使用保存的 Access Key 作为角色来源、账户分组与禁用。
- **资源**：跨账户/区域 EC2 与 Lightsail 清单，按真实账户身份去重，后台缓存、搜索、局部失败反馈。
- **批量任务**：创建、删除、启动、停止、重启，单批最多 100 项；预览固定目标后确认提交，逐项状态及审计。
- **EC2 创建**：按需 Linux、AMI、架构检查、现有子网/安全组、根盘、公网 IP、密钥对、实例角色，以及固定版本的 Launch Template。
- **Lightsail 创建**：区域套餐、Linux 镜像、可用区、密钥对、价格预览。
- **DIY 初始化**：SSH 公钥、root 登录策略和密码哈希、AWS 入站防火墙、首次启动 Bash 脚本，支持保存模板与单次覆盖。
- **SSH 脚本**：加密连接凭据、强制 SHA256 主机指纹、按实例绑定的独立连接、环境变量参数、可选免密 sudo、超时、退出码与加密保存的截断输出。
- **流量**：入站/出站、平均 Mbps、1 小时/1 日/7 日/30 日及自然日/月查询；固定桶去重、迟到数据修正、完整性标识和监控实例排名。
- **自动化**：通知、SSH 脚本、停机；连续超限、恢复阈值、冷却、每日上限、维护期、标签动态匹配、集合汇总阈值、历史模拟、规则暂停和全局紧急暂停。
- **其他**：Lightsail 静态 IP、套餐元数据、TCP 检测与历史、跨账户费用汇总、任务历史与审计。

网络流量是 AWS 指标，**不是账单流量或套餐剩余额度**。停机后磁盘、IP、Lightsail 套餐等费用可能继续产生。删除实例默认不释放独立 IP、磁盘和快照，EC2 按资源原有磁盘删除策略执行，尊重终止保护。

## 启动

### Docker

```bash
cp .env.example .env
# 编辑 APP_PASSWORD，至少 16 位；按需配置 AWS_REGIONS、Telegram、COOKIE_SECURE。
docker compose up -d --build
```

`AWS_REGIONS=auto` 使用 AWS 商业分区默认启用的区域，并在账户体检完成后纳入该账户另行启用的区域。Lightsail 只显示其支持的区域。区域发现使用监控进程和 `ec2:DescribeRegions` 权限。已有逗号分隔的区域白名单会继续生效。已有部署可将 `AWS_REGIONS` 改为 `auto`，重启 Web 和两个工作进程后启用自动发现。中国区、GovCloud 或有明确扫描范围的部署可填写各自的区域白名单。

在「实例列表 → 扫描区域」可以为当前账户勾选清单扫描范围。自动模式初始勾选原来的 6 个常用区域中仍可用的区域，显式白名单模式初始勾选白名单中的区域。后台清单与「刷新 AWS 清单」均按保存的范围读取实例，按标签匹配实例的规则也使用该清单。

Docker 镜像直接打包仓库中的 `static/app/` 预编译前端。部署不需要 Node.js，也不执行 npm 安装或构建。发布和上传时请包含整个 `static/app/`。修改前端后，在开发机或 CI 执行下方的前端构建命令，将新产物随代码一起部署。

Web 默认仅映射到 `127.0.0.1:8000`，可通过已有 HTTPS 反代访问。纯本机 HTTP 测试需设置 `COOKIE_SECURE=false`。

首次启动后，在“ AWS 账户”添加凭据。共享 Profile 可另行只读挂载，Web Access Key 账户不依赖 `.aws` 目录。

### 原生 Linux / aaPanel

```bash
cd frontend
npm ci
npm run typecheck
npm run build
cd ..
sudo bash deploy/install.sh --user "$USER"
sudo awscc status
sudo awscc health
```

源代码与运行目录分开。升级前在源目录完成前端构建，再执行：

```bash
sudo awscc upgrade /path/to/aws-control-center
```

安装器要求存在 `static/app/index.html`。没有构建产物时主页返回 503，不再回退旧 UI。

服务是 `awscc-web`、`awscc-worker`、`awscc-task-worker`。工作进程均需要同一数据目录、配置和加密密钥。不要额外运行旧版 Worker。

## 使用流程

### 真实 AWS 联调

开发机安装项目的 Python 依赖后，在仓库根目录执行 `python deploy/live_test.py`。启动器在同一终端管理 Web、监控和任务三个进程，默认监听 [本机联调台](http://127.0.0.1:8766)。开发数据在 `DATA_DIR/live-test`，默认管理员密码从其中的 `local-login.txt` 读取，也可以在启动前设置 `AWSCC_TEST_PASSWORD`。联调环境只列出在此环境绑定的凭据。远程部署通过 HTTPS 反代进入，并为三个进程一致设置 `AWSCC_LIVE_TEST=true`。

1. 在「AWS 账户 → 真实 AWS 联调」输入别名、12 位预期账户 ID、Access Key ID 和 Secret Access Key。密钥由服务端调用区域 STS 校验，网络和凭据错误会显示不同原因。若部署环境限制出站 HTTPS，需要让三个服务进程都能连接 AWS 区域端点。进入只读诊断区可逐项检查身份、账户信息、EC2 目录、配额、昨日账单、SSM 及请求 ID。
2. 在目标区域选择子网和与镜像架构匹配的规格。可以复用同 VPC 的已有安全组，也可以勾选「创建演练专用安全组（仅出站）」。联调页可查找 Ubuntu 24.04 LTS 和 Amazon Linux 2023 的区域公开 AMI，并接受手填 AMI ID。专用组适合 SSM 核验，实例需有 SSM Agent、受管实例角色以及到 SSM 的网络通路。使用 SSH 核验时选择允许指定来源入站的已有安全组，并绑定经过主机指纹核对的连接。登记后先核对预览再确认创建。启用到期自动清理后，需保持监控及任务进程运行。
3. 依次完成创建、重启、停机、启动。任务详情应看到三个不同的 Boot ID、同一脚本版本和退出码。机内 `/var/lib/awscc/first-exercise` 应有一行，`/var/lib/awscc/boot-exercise` 应有三行。结束时预览清理、确认终止，再点击「清理专用安全组并复查」或「复查磁盘」。专用组通过归属核对且没有关联后才删除，共享组会列入保留清单。实例创建失败后留下的专用组可在同一页清理。网卡依赖、残留卷和 AWS 错误会保留在运行记录中，便于复查。

### 账户、启动和账单

侧栏按工作区组织。顶部可直接切换已启用的账户。进入「实例」可查看实例和网络，点击「新建实例」后提交会进入「运维 → 任务中心」。实例列表勾选目标后使用「批量操作」，远程命令在列表下方的「SSH 与脚本」。流量监控、规则和通知位于「监控与自动化」，初始化模板、脚本库、SSH 连接和审计位于「运维」。

打开 EC2 的「详情」可分别查看网络、SSH 密钥和开机记录。网络页可核验安全组、路由表和网络 ACL，并通过 SSM 或已绑定的 SSH 连接读取 Linux 系统防火墙状态。SSH 密钥页支持通过 SSM 向指定 Linux 用户添加公钥，也支持通过已校验主机指纹的 SSH 连接维护当前用户的公钥。移除旧公钥前，先用新私钥建立并保存 SSH 连接，系统会实际用这把私钥登录后再移除指定公钥。

- **账户体检**会分别展示本地绑定时间和 AWS 账户创建时间。在“AWS 账户”激活目标账户后查看区域扫描进度。后台按账户分页读取 EC2、VPC 配额，默认每六小时刷新。可以在某一区域加载其他服务并单独刷新。刷新失败时保留上次成功值，账户体检和创建预览都会标注过期缓存。缺失使用量显示“未知”。同一成员账户的费用按 Linked Account ID 筛选。
- **每次开机脚本**适用于安装了 cloud-init 和 systemd 的 EC2 和 Lightsail Linux 镜像。首次初始化成功后启动 `awscc-boot.service`，后续开机由 systemd 执行。两类启动脚本均可用 `"$AWSCC_INSTANCE_NAME"` 读取当前实例名称。EC2 通过 SSM 或已绑定的 SSH 读取退出码。Lightsail 可绑定有 root 或 sudo 权限的 SSH 连接后，使用「批量操作 → 核验初始化」读取执行结果。
- **EC2 实例**运行时可在实例列表查看开机记录、预览改组和绑定公钥。选择全协议预设时，预览会列出双向放通的地址族。选择已有组时，预览会列出各组的入站和出站规则，规则变化后须重新预览。可单独查看网卡所在子网的路由表和网络 ACL，实例系统防火墙通过 SSH 或 SSM 核验。
- **成本分析**支持按月同步每日流量明细，查询已填写规则的账户会在后台持续刷新。可按 AWS 账单费用设阈值，或按指定单位填写额度、单价、币种生成报价。Lightsail 套餐超额可按 AWS 的 `DataXfer-Out-Overage-Bytes` 用量类型复核。AWS 账单有延迟；更早的指标预警可在流量监控规则中设置。需要资源、单价、传输两端时可导入同账期标准 CUR CSV。[AWS Lightsail 账单用量类型](https://docs.aws.amazon.com/lightsail/latest/userguide/understanding-your-amazon-lightsail-bill.html)
- **Telegram**在成本页设置频道和有发帖权限的 Bot，点“发送测试消息”验证投递。频道供本环境的监控与费用规则共同使用。发往真实频道前可先在开发部署配置单独频道。测试环境的环境变量为 `AWSCC_TEST_TELEGRAM_BOT_TOKEN`、`AWSCC_TEST_TELEGRAM_CHAT_ID`。

### IAM 与验收

| 操作 | 对应权限和范围 |
| --- | --- |
| 绑定与读取 | STS GetCallerIdentity；账户日期需要 `account:GetAccountInformation`；区域发现需要 `ec2:DescribeRegions`；配额需要 `servicequotas:ListServices`、`ListServiceQuotas`、`ListAWSDefaultServiceQuotas`。CloudWatch 用量和 EIP 计数分别使用 `cloudwatch:GetMetricStatistics`、`ec2:DescribeAddresses` |
| 单台 EC2 演练 | EC2 目录与状态 Describe 权限，包括镜像、规格、子网、安全组、卷、实例属性。写操作使用 `RunInstances`、`CreateTags`、`RebootInstances`、`StopInstances`、`StartInstances`、`TerminateInstances`；`iam:PassRole` 限定到测试角色。按 AWS 支持的资源类型、区域与标签条件收窄 |
| 可选网络、密钥和 SSM | `ec2:CreateSecurityGroup`、`AuthorizeSecurityGroupIngress`、`AuthorizeSecurityGroupEgress`、`ModifyNetworkInterfaceAttribute`、`ImportKeyPair`。清理演练专用组需要 `ec2:DescribeNetworkInterfaces` 和 `ec2:DeleteSecurityGroup`，写权限可用 `awscc-live-run` 资源标签收窄。网络检查使用 `ec2:DescribeRouteTables` 和 `ec2:DescribeNetworkAcls`。公开镜像目录使用 `ssm:GetParameters`。SSM 核验和公钥绑定使用 `ssm:SendCommand`、`ssm:GetCommandInvocation`，诊断还使用 `ssm:DescribeInstanceInformation`。SendCommand 限定到允许管理的实例和所需文档 |
| 成本 | AWS Billing 中启用 Cost Explorer 并提供 `ce:GetCostAndUsage`、`ce:GetDimensionValues`。页面显示查询错误和上次同步时间。上传 CUR 时只导入账期和账户匹配的传输行 |

升级时先正常停止任务进程。它收到停止信号后会完成已经领取的操作，并停止领取下一条任务。用 SQLite 在线备份，或在三个进程停止后备份控制库、指标库和凭据密钥。先在副本启动新版本，验证旧模板与未完成任务，再重启实际部署。需要回退时，先用 ClientToken、实例 ID 与任务标签核对升级后产生的资源，再恢复对应数据库和密钥。Linux 执行器的离线回归可用 `bash tests/boot-cycle-smoke.sh` 验证。

遇到发布异常时，可将 `AWSCC_PAUSE_QUOTA_SCANS`、`AWSCC_PAUSE_BILLING_SYNC`、`AWSCC_PAUSE_INSTANCE_CREATION` 分别设为 `true` 来暂停相应功能。保持 Web 和两个工作进程的配置一致，重启后在 `GET /api/health` 的 `rollout_pauses` 查看状态。历史账单和配额快照仍可查看，已提交的创建仍可核验和清理。恢复创建前先检查暂停期间积压的创建任务。

1. 在“AWS 账户”添加凭据并激活所需账户。控制台各业务页随当前账户切换，后台清单更新后即可查看资源。
2. 在创建页选择区域与服务，填写配置、模板或脚本。
3. 核对预览中的账户、区域、实例及关联磁盘策略，输入 `EXECUTE`；删除需输入 `DELETE`。
4. 在任务中心查看 AWS 提交与最终资源核验。实例运行不代表初始化已完成，可配置 SSH 后执行“核验初始化”。
5. 创建 SSH 连接时，通过可信渠道核对主机指纹；私钥/密码只在提交时传送，不回显。复制连接版本时需重新提供凭据。
6. 在监控规则选择实例、窗口和阈值。默认只通知；明确选择自动执行模式后，按动作顺序执行脚本和停机。

同一账户下，同名规则保存新版本时会停用旧版本；任务已保存配置快照。跨账户的历史规则仍可通过 CLI 管理。全局暂停阻止未开始的自动化动作，不会终止已经运行的远程命令。

使用 root 密码登录时，在初始化模板选择「允许密码」并启用 SSH 密码认证，每次创建时填写 root 初始密码。创建预览会显示实际 SSH 策略。模板的公钥在允许 root 登录时会添加到 root，设置额外用户时也会添加给该用户。

新实例的启动日志会记录系统 root 密码、SSH 公钥和 SSH 配置的应用结果。现有实例可先用 AWS 控制台默认用户登录，运行 `sudo passwd root` 交互式重设密码。然后用 `sudo passwd -S root` 检查系统账户，用 `sudo sshd -T -C user=root,host=localhost,addr=127.0.0.1` 检查 root 的 SSH 策略，两者是独立的设置。

如需在现有实例恢复 root SSH，在 `/etc/ssh/sshd_config` 的全局区检查 `PermitRootLogin yes`、`PasswordAuthentication yes` 和 `PubkeyAuthentication yes`。如镜像对 root 有 `Match` 规则，确认该规则也允许所选认证方式。公钥放在 `/root/.ssh/authorized_keys`，目录权限为 `700`，文件权限为 `600`。保留当前 AWS 控制台会话，运行 `sudo sshd -t` 校验配置后再重载 `ssh` 或 `sshd` 服务，并在新会话中测试。

EC2 初始化模板支持 TCP/UDP、端口范围和 IPv4/IPv6 来源。配置规则时，EC2 在启动前为该 VPC 创建或复用专用安全组。

Lightsail 新建页按 IPv4 和 IPv6 分别配置公网入站防火墙。默认沿用镜像的 AWS 规则。开启某一侧的自定义后，可选择 SSH、DNS 等应用预设、全部协议、全部 TCP/UDP、ICMP 或自定义范围。限制 SSH 来源时可为 IPv4 额外允许 Lightsail 网页 SSH。未自定义的地址族保留镜像默认规则，自定义侧清空规则会关闭这一侧的所有公网入站。出站始终由 Lightsail 放行。已有初始化模板的规则会按地址族带入新建页。在创建或删除预览中勾选确认后提交。 [AWS Lightsail 防火墙](https://docs.aws.amazon.com/lightsail/latest/userguide/understanding-firewall-and-port-mappings-in-amazon-lightsail.html)

在「实例 → 实例列表」勾选正在运行、使用动态公网 IPv4 的实例，选择「批量操作 → 更换公网 IP」。EC2 通过主网卡重新分配动态地址，需要只有一块网卡。Lightsail 按账户和区域逐台绑定、解绑并释放任务专用的临时静态 IP，需要空闲的静态 IP 配额。更换期间公网连接会中断。任务中心显示原地址和核验后的新地址。

## 监控与可靠性

- 默认 5 分钟采样；已开启详细监控的 EC2 可选择 1 分钟。不会自动开启付费详细监控。监控 Worker 默认每 5 分钟评估一次（可设置 MONITOR_INTERVAL_SECONDS，最低 60 秒），预留 10 分钟指标延迟。
- 首次采集回填最近 30 天及当月可用数据；1 分钟数据首次回填限制为 14 天。回填后仍有缺失的窗口不会执行自动资源修改。
- 最近 2 小时重复拉取并更新同一个时间桶，不能累加重叠窗口。原始数据保留 14 天，小时聚合 90 天，日聚合 730 天。
- 已知创建时间的实例从创建后的完整采样周期计算覆盖率；外部 EC2 不使用可能随开机变化的 LaunchTime 假定创建时间。
- 默认连续两次完整评估超限触发；冷却 3,600 秒，恢复阈值为触发值的 90%，每条规则每天最多触发 3 次，可修改。
- 持续超限默认只触发一次；滑动窗口恢复后重置，自然日/月规则在周期切换后重新布防。
- 自动化触发事件先落库，通过固定事件标识关联任务；丢失回执后复用同一任务。Telegram 通知最多尝试 5 次，不阻塞实例动作。
- 修改 AWS 资源的 SDK 调用禁止自动重放。超时、服务端不明确错误或 Worker 租约中断进入 `unknown`，先核验再决定是否新建任务。
- EC2 创建使用稳定 ClientToken；Lightsail 使用任务标签核验归属。重启核验只证明 AWS 请求被接受，结果标注 `request_accepted`。
- 任务 Worker 默认最多 5 个执行线程，SSH 最多 2 个并行。自动化同一任务的步骤顺序执行，脚本超时后仍可继续停机。

`control.db` 保存账户、配置、任务与审计；`metrics.db` 保存指标。连接凭据、模板和任务执行配置使用现有 Fernet 密钥加密。root 明文密码不写入任务，启动数据仍会传给 AWS；不要将长期秘密写入自定义脚本。

## API 与 CLI

主要接口：

| 接口 | 用途 |
| --- | --- |
| `/api/login`、`/api/session`、`/api/logout` | 登录、会话与 CSRF |
| `/api/key-accounts`、`/api/accounts`、`/api/account-settings` | 凭据、角色、分组和启用状态 |
| `/api/resources`、`/api/resources/refresh` | 查询清单缓存，或立即从 AWS 刷新当前账户 |
| `/api/catalog` | 区域创建选项 |
| `/api/tasks/preview`、`/api/tasks` | 固定预览与确认入队 |
| `/api/tasks/{id}`、`cancel`、`verify` 子路径 | 任务详情、取消与核验 |
| `/api/configurations?kind=bootstrap\|script\|connection\|rule` | 版本化配置 |
| `/api/traffic`、`/api/traffic/summary` | 单实例流量与监控资源汇总 |
| `/api/events`、`/api/rules/{id}/simulate` | 触发历史与模拟 |
| `/api/automation/pause?paused=true` | 全局暂停 |
| `/api/health`、`/api/audit`、`/api/cost` | 状态、审计与成本 |

所有 API 需要登录；修改操作需要 `X-AWSCC-CSRF`。费用可使用 `profile=all`，清单使用 `profiles` 逗号列表。前端轮询缓存和任务，不持续调用全量 AWS 扫描。

原生 CLI 与 Web 复用同一服务层，使用服务用户身份：

```bash
sudo awscc instances list --profile all --json
sudo awscc tasks list --json
sudo awscc tasks show TASK_ID --json
sudo awscc tasks verify TASK_ID --yes
sudo awscc tasks cancel TASK_ID --yes
sudo awscc configurations list --kind rule
sudo awscc rules save --file rule.json --yes
sudo awscc rules disable RULE_ID --yes
sudo awscc traffic report --profile default --region us-east-1 --service ec2 --instance i-EXAMPLE --window 7d
sudo awscc automation pause --yes
sudo awscc automation resume --yes
sudo awscc automation events
sudo awscc cost report --profile all
```

批量任务 JSON 示例，先保存为 `task.json`：

```json
{
  "request_key": "replace-with-a-unique-uuid",
  "items": [{
    "kind": "stop",
    "target": {"profile": "default", "region": "us-east-1", "service": "lightsail", "instance": "my-server"}
  }]
}
```

执行 `sudo awscc tasks preview --file task.json`，将返回的 `preview_id` 和 `confirm: "EXECUTE"` 加入同一文件，保留原 `request_key`，再执行 `sudo awscc tasks submit --file task.json --yes`。预览 15 分钟有效；请求不明确时保留标识，检查任务而不是换标识重试。

## IAM 权限与网络

按使用的功能分别授权，避免直接使用 AdministratorAccess：

- 身份：`sts:GetCallerIdentity`，角色账户另需 `sts:AssumeRole` 与目标信任关系。
- EC2：实例、镜像、规格、子网、VPC、安全组、密钥对、启动模板及实例属性的 Describe 权限；按需授予 `RunInstances`、`CreateTags`、`StartInstances`、`StopInstances`、`RebootInstances`、`TerminateInstances`。
- 实例角色需要针对指定角色的 `iam:PassRole`；主机 SSH 脚本不使用面板的 AWS 密钥。
- Lightsail：实例、区域、套餐、镜像、密钥对和指标查询；按需授权创建、删除、启停、重启及静态 IP 操作。
- 模板防火墙：EC2 需要 `ec2:CreateSecurityGroup` 和 `ec2:AuthorizeSecurityGroupIngress`，Lightsail 需要 `lightsail:GetInstancePortStates`、`lightsail:PutInstancePublicPorts` 和 `lightsail:GetOperation`。
- 公网 IPv4 更换：EC2 需要 `ec2:DescribeNetworkInterfaces` 和 `ec2:ModifyNetworkInterfaceAttribute`。Lightsail 需要 `lightsail:GetStaticIp`、`lightsail:AllocateStaticIp`、`lightsail:AttachStaticIp`、`lightsail:DetachStaticIp`、`lightsail:ReleaseStaticIp` 和 `lightsail:GetOperation`。
- 流量：EC2 需要 `cloudwatch:GetMetricStatistics`；Lightsail 需要 `lightsail:GetInstanceMetricData`。
- 成本：`ce:GetCostAndUsage` 与账户账单访问能力。

权限错误会显示在清单、预览、任务或采集详情中。创建预览仅验证配置与元数据，不能保证提交时的配额、容量或所有写入权限。

SSH 必须从面板服务器到实例可达，安全组及主机防火墙应允许相应来源。仅接受 AWS 返回的实例地址，拒绝回环、链路本地、组播等地址，主机指纹变化会阻止执行。

## 升级、备份和历史数据

升级前备份配置、数据库和加密密钥。原生部署执行：

```bash
sudo awscc backup
```

备份位于 `/var/backups/aws-control-center/`，包含两份 SQLite 一致性备份、`credential.key` 和配置，文件权限为 0600。使用环境变量加密密钥时必须保留对应配置。Docker 部署可停止三个服务后备份 `.env` 和整个 `data/`，再启动服务。

升级采用新增表迁移，不删除已有记录：

- 旧创建任务在新任务中心显示为 `archived`，保留原提交状态；不会自动继续旧版尚未完成的创建请求。
- 旧监控规则由新 Worker 验证资源后一次性导入，仅通知，不启用自动资源动作。无法访问的实例以禁用规则导入并标记复核，原数据仍保留；重新启用时再次验证账户和实例身份。
- 旧一小时滑动窗口采样不进入新日/月累计，避免重复统计。
- 旧告警和采样通过新事件接口提供历史记录，不恢复旧 API 或页面。

回退需要停止全部服务，恢复匹配版本的代码、数据库、密钥和配置；不要将旧 Worker 指向已经运行新任务的数据库。

## 开发验证

```bash
python -m pip install -r requirements.txt pytest httpx
python -m pytest -q
cd frontend
npm ci
npm run typecheck
npm run build
```

CI 配置包含后端测试、前端类型检查与构建、浏览器操作、Linux 启动脚本以及 Compose 和 systemd 部署烟测。自动化测试使用临时数据和模拟 AWS 响应。

本地已通过浏览器操作和 Linux 启动脚本测试，并用真实 AWS 账户核对了区域配额与流量超额账单。各项验证的环境、待验项目和复现步骤见[联调验收记录](docs/acceptance.md)。

当前支持单管理员和单机部署；没有团队 RBAC、Spot、自动创建网络、进程级流量 Agent、自动创建/删除/替换实例规则。规则支持显式实例集合或标签动态匹配，可逐实例或按集合汇总判断；每条规则最多 100 台，触发时冻结目标。
