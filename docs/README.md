# Horcrux 文档索引

最后更新：2026-12-19

这个索引只做两件事：

1. 告诉你当前该读哪篇。
2. 把历史设计/评审和当前 runbook 分开。

## 状态约定

- **Current**：当前 runbook 或当前入口，命令可直接照做。
- **Reference**：某个子系统的参考，不代表完整运行流程。
- **Historical**：设计/评审/backlog 快照，不是当前操作指南。

历史文档保留作实现证据；当前操作以“Start here”为准。

## Start here

| 我要做什么 | 读哪篇 |
|---|---|
| Horcrux 总览、CLI、输出 | [`../HorcruxSourceCode/README.md`](../HorcruxSourceCode/README.md) |
| GlusterFS 单机手动准备 / standalone 调试 / resume | [`../HorcruxSourceCode/restore/GLUSTERFS_MANUAL_SETUP.md`](../HorcruxSourceCode/restore/GLUSTERFS_MANUAL_SETUP.md) |
| GlusterFS 72h 分段 campaign / 自动 recovery / state | [`../HorcruxSourceCode/restore/GLUSTERFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/GLUSTERFS_CAMPAIGN.md) |
| NFS 72h 分段 campaign / 自动 recovery / state | [`../HorcruxSourceCode/restore/NFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/NFS_CAMPAIGN.md) |
| HMDFS 72h 分段 campaign / 自动 recovery / state | [`../HorcruxSourceCode/restore/HMDFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/HMDFS_CAMPAIGN.md) |
| OrangeFS 72h 分段 campaign / 自动 recovery / state | [`../HorcruxSourceCode/restore/ORANGEFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/ORANGEFS_CAMPAIGN.md) |
| Horcrux host 侧 VM watchdog（通用引擎、NFS、HMDFS、OrangeFS 与 GlusterFS 实现） | [`horcrux-vm-watchdog.md`](horcrux-vm-watchdog.md) |
| NFS 单机 3-mount 48h standalone 运行 | [`../HorcruxSourceCode/RUN_NFS_48H.md`](../HorcruxSourceCode/RUN_NFS_48H.md) |
| HMDFS/GlusterFS/NFS/OrangeFS restore 脚本 | [`../HorcruxSourceCode/restore/README.md`](../HorcruxSourceCode/restore/README.md) |
| Feedback 设计、输出、resume 语义 | [`horcrux-feedback-measurement.md`](horcrux-feedback-measurement.md) |
| Native tracer contract | [`../HorcruxSourceCode/native/README.md`](../HorcruxSourceCode/native/README.md) |
| libucov build/deploy/role/broker | [`../HorcruxSourceCode/native/ucov/README.md`](../HorcruxSourceCode/native/ucov/README.md) |
| 单机多 client 拓扑/为什么这样配 | [`single-host-multi-client.md`](single-host-multi-client.md) |

## Reference

| 文档 | 用途 |
|---|---|
| [`glusterfs-tracer-implementation-spec.md`](glusterfs-tracer-implementation-spec.md) | GlusterFS BPF/tracer 实现参考；不是当前 runbook |
| [`executor-file-tree-restore.md`](executor-file-tree-restore.md) | EIFuzz/Go pipeline 的 restore 设计；Horcrux Python 见 restore/README.md |
| [`kernel-build-glusterfs-bpf.md`](kernel-build-glusterfs-bpf.md) | 5.15 kernel/BPF 构建记录 |

## Historical

| 文档 | 日期 | 说明 |
|---|---|---|
| [`glusterfs-adaptation-plan.md`](glusterfs-adaptation-plan.md) | 2026-11 | 多 VM 3-3 GlusterFS 设计/计划 |
| [`glusterfs-config-and-scripts.md`](glusterfs-config-and-scripts.md) | 2026-11 | 多 VM config/scripts/restore |
| [`glusterfs-nfs-adaptation-plan.md`](glusterfs-nfs-adaptation-plan.md) | 2026-10/11 | GlusterFS/NFS 早期适配记录 |
| [`glusterfs-review-backlog.md`](glusterfs-review-backlog.md) | 2026-11-19 | GlusterFS review backlog 快照 |
| [`horcrux-review-findings.md`](horcrux-review-findings.md) | 2026-12-03 | Horcrux feedback review 快照；状态可能过时 |
| [`nfs-full-support-plan.md`](nfs-full-support-plan.md) | 2026-11 | 多 VM NFS 全功能计划 |
| [`nfs-review-backlog.md`](nfs-review-backlog.md) | 2026-11-27 | NFS review backlog 快照 |

这些文档记录当时的设计、实现和评审结论；当前操作以 Start here 为准。

## Out of scope

以下不是 Horcrux 运行文档，不在本次清理范围：

- `hmdfs-*.md`：HMDFS bug/分析记录
- `paper-*.md`、`ppt-*.md`、`figure-*.md`：论文/汇报材料
- `seed-*.md`、`causal-root-*.md`、`mutation_architecture.md`、`triage-minimize-redesign.md`：研究/设计笔记
- `dfs-candidates.md`、`rename-policy-abstraction-notes.md` 等：研究记录

## 文档维护规则

- 当前文档顶部写 `状态：当前...` 和最后核对日期。
- 历史文档顶部写 `历史文档（日期）`，并链接当前入口。
- 同一操作只保留一处完整步骤，其他文档用链接。
- 不把当前命令复制到历史文档里，避免两边漂移。
