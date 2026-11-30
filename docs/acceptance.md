# 联调验收记录

更新于 2026-11-30。下表分别记录仓库回归和外部验收。真实账户 ID、凭据、资源清单和账单金额仅保留在本地联调环境。

| 链路 | 已核验 | 仍待核验 |
| --- | --- | --- |
| 账户绑定与区域配额 | 真实账户通过 STS 校验，可读取创建时间并发现 34 个区域。两个区域的标准按需 vCPU 快照与独立 GetServiceQuota 调用一致。模拟测试覆盖分页、仅默认值、零配额、权限失败后保留过期缓存、别名隔离、分区端点选择 | 69 个扫描项中 67 项已有成功快照。巴林区域的 EC2 和 VPC 配额读取超时，AWS Health Dashboard 将该区域标为服务中断。后台保留错误并重试。[AWS 巴林区域事件](https://health.aws.amazon.com/health/status?eventID=arn%3Aaws%3Ahealth%3Aus-east-2%3A%3Aevent%2FMULTIPLE_SERVICES%2FAWS_MULTIPLE_SERVICES_OPERATIONAL_ISSUE%2FAWS_MULTIPLE_SERVICES_OPERATIONAL_ISSUE_67084_0A6A325AD2F) |
| EC2、Lightsail 与启动脚本 | Ubuntu 和 Amazon Linux EC2 均通过实际创建、首次脚本、重启、停机后启动及清理验收。另在临时 Ubuntu EC2 验证了三种 root SSH 策略以及通过 SSM 读取系统防火墙。Lightsail 通过实际创建、首启脚本、SSH 登录和删除验收。测试子网的主路由表和网络 ACL 已经由 AWS API 核实。独立 AWS 回查确认演练专用组与根盘均已清除，共享组保留。模拟回归覆盖 SSM 公钥任务、创建失败或回执丢失后的清理、归属不符、网卡依赖，以及系统防火墙读取延迟和管理通道不可用 | — |
| 流量费用 | 真实账户同步当前及上一账期。按成员账户、区域、服务和 AWS 用量类型独立查询当月一项 Lightsail 超额，与每日数据累加的费用和数量完全一致。模拟回归覆盖报价、重叠进程投递去重、Telegram 429 的等待时间和页面失败状态。联调机的 Telegram HTTPS 端点可达 | 按要求由人工在测试频道验证 Telegram 实际投递 |
| 发布与恢复 | 当前版本通过 132 项 Windows Python 回归、两项 WSL Dash 首启回归、前端构建和浏览器烟测。Linux 开机执行器、公钥落盘及 SIGTERM 完成当前任务的行为此前已核验。SQLite 副本验证了备份恢复、幂等迁移及续跑旧任务。两套发布清单分装后的三进程冷启动均通过，首页和静态资源一致。暂停期间缓存仍可查看，已提交的创建仍可核验，清理继续执行。提交 `c507453` 的 Compose 和原生 systemd 安装与备份烟测通过。[GitHub Actions 验收记录](https://github.com/cg3s/aws-control-center/actions/runs/46352534853) | 最新本地提交的实际 Compose 和系统级安装待仓库 CI 复验 |

## 复现

1. 在 `frontend` 目录执行 `npm ci`、`npm run typecheck`、`npm run build`。构建完成后再运行后端的静态资源测试。
2. 在项目虚拟环境执行 `python -m pytest -q`；在 Linux 执行 `bash tests/boot-cycle-smoke.sh`。后者只使用临时目录和模拟内核 boot ID。
3. 安装 Playwright 及 Chromium 后执行 `python tests/browser_smoke.py`。Windows 可设置 `AWSCC_SMOKE_BROWSER=msedge` 使用本机 Edge。测试启动独立的模拟服务和临时浏览器配置。
4. 运行 `python deploy/live_test.py`。真实演练按 [README 的使用流程](../README.md#使用流程) 操作。核验结束时在真实联调页展开对应运行，核对实例 ID、任务、脚本退出码、时间、卷及清理结果。费用核对使用相同账期和维度，保留 AWS 的预估标记。

## 真实创建验收

2026-11-30 在测试账户的 `us-east-1` 执行。EC2 使用按需 `t3.micro`、12 GiB gp3 根盘、自动分配公网 IPv4、已有安全组和只带 SSM 托管策略的实例角色。Lightsail 使用带公网 IPv4 的 Linux Nano（`nano_3_0`）。实例 ID、AWS 请求 ID 和磁盘记录可在本地联调的运行或任务详情中查阅。

| 服务和镜像 | 运行或创建任务 | 已验证结果 |
| --- | --- | --- |
| EC2 Ubuntu 24.04 LTS x86_64 | `0802e6db-f839-4404-b726-42bc9aa88885` | 创建、重启、停机后开机分别获得 `377cc218…`、`fcfc2283…`、`a1ba0601…`。每次脚本退出码为 0，最终首次脚本计数为 1、开机脚本计数为 3。AWS 回查为 `terminated`，根盘已释放 |
| EC2 Amazon Linux 2023 x86_64 | `39e51465-9fd3-437f-a839-b5f2b512cd8f` | 创建、重启、停机后开机分别获得 `614bed6d…`、`f9b3ba05…`、`a77f3969…`。每次脚本退出码为 0，最终首次脚本计数为 1、开机脚本计数为 3。AWS 回查为 `terminated`，根盘已释放 |
| Lightsail Amazon Linux 2023 | `60b8c3d1-a95f-4e43-ab65-09df3bd84f1a` | 创建达到 `running`。使用 AWS 临时 ECDSA SSH 证书并比对 AWS 主机指纹，确认 cloud-init 完成、首次脚本记录 `6cc6ee5c…` 与当前 boot ID 一致、`PermitRootLogin no` 生效。删除任务成功，独立 `GetInstance` 回查返回 `NotFoundException` |
| Lightsail Debian 13 | `fa50a21c-6278-4d43-b0ae-767b8a6d3adf` | 在东京区域验证 Lightsail 外层 `/bin/sh` 能启动 Bash 初始化。cloud-init 和自定义首次脚本均成功。分别使用密码和 Ed25519 私钥从独立 SSH 会话登录 root，均返回 UID 0。删除后独立 AWS 回查返回 `NotFoundException` |
| Lightsail 创建防火墙 | `929c23a5-b61c-4be0-8fc3-6356bf65cd58` | 在东京区域由控制台任务创建。AWS 回读确认 IPv4 已应用网页 SSH、全部协议、ICMP 和 DNS 的 TCP/UDP 规则，IPv6 保留镜像的 SSH 和 HTTP 默认规则。另在临时实例验证 ICMPv6 和清空规则。浏览器烟测覆盖创建与删除的勾选确认。临时实例均已清理 |
| EC2 Ubuntu 24.04 LTS root SSH | `c73c9c5e-0252-441d-acc4-0e736da47f10` | 经 SSM 发起多次独立的机内 SSH 连接。允许密码时有效密码和公钥均成功。仅公钥时公钥成功且同一密码被拒绝。禁用 root SSH 后两种登录均被拒绝。实例已终止、根盘已释放 |
| EC2 Ubuntu 24.04 LTS 系统防火墙 | `490f0010-8779-4020-8cae-7d0605796706` | 通过 SSM 读取五项状态。ufw 未启动，firewalld 检查工具未安装，nftables、iptables 和 ip6tables 本次未发现规则或规则表。实例已终止，根盘和仅出站的专用安全组已清除 |
| EC2 Ubuntu 24.04 LTS 专用安全组 | `a01632ac-7157-40ce-b650-921b0c9f819c` | 创建预览显示本次演练的组名。实际创建的组有运行标签、无入站规则，SSM 脚本核验成功。终止预览包含专用组 ID 和待核对的卷。终止后清理成功，AWS 独立回查确认专用组与根盘均不存在，原共享组仍在 |
