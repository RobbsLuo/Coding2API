# COD-292 失败明细清理复核记录（生产一致性快照）

本记录只做**只读预览**取证：全程未对任何库执行写入 / 删除，未使用 `--apply`，未改脚本代码与统计口径。

## 1. 环境与库清单（绝对路径）

- 任务 worktree：`/Users/robbs/.rl-harness/worktrees/COD-292`
- 主仓数据目录：`/Users/robbs/Develpment/PartTimeJob/coding2api/data/`
- 主库：`/Users/robbs/Develpment/PartTimeJob/coding2api/data/coding2api.sqlite3`
- 备份目录：`/Users/robbs/Develpment/PartTimeJob/coding2api/data/backups/`
- 本次复核使用的快照（绝对路径）：
  `/Users/robbs/Develpment/PartTimeJob/coding2api/data/backups/coding2api-20261217-231047.sqlite3`
  - 大小 356352 字节，mtime `2026-12-18 07:10:47`（本地时区）
  - 由 `scripts/backup_db.py`（`VACUUM INTO` + `integrity_check`）生成，非直接拷贝运行中的主库

> 注意：快照位于**主仓** `data/backups/`，不在 worktree 内（worktree 的 `data/` 只有主库与 `-wal`/`-shm`，无 `backups/`）。下文命令一律写绝对路径，避免在 worktree 里跑出 `no such file`。

## 2. 数据取证（`sqlite3 "file:<路径>?mode=ro"`）

| 库 | usage_events | usage_hourly | usage_hourly_dim | log_events |
| --- | --- | --- | --- | --- |
| 主库 `data/coding2api.sqlite3` | 0 | 0 | 0 | 500 |
| `backups/coding2api-20261217-231047.sqlite3` | 0 | 0 | 0 | 500 |
| `backups/coding2api-20261212-045816.sqlite3` | 0 | 0 | 0 | 400 |
| `backups/coding2api-20261206-232048.sqlite3` | 0 | 0 | 0 | 125 |

四份库口径一致：三张用量表全空，`log_events` 随备份时间单调递增（125 → 400 → 500）。这说明本机实例只跑过日志、从未写过用量——**不是生产数据**（`scripts/_common.evidence` 的空库说明行正是按这个对照表判定的）。

## 3. 只读预览（先 purge，再 cleanup）

### 3.1 `scripts/purge_failure_stats.py`

```bash
cd /Users/robbs/.rl-harness/worktrees/COD-292
uv run python scripts/purge_failure_stats.py \
  --db /Users/robbs/Develpment/PartTimeJob/coding2api/data/backups/coding2api-20261217-231047.sqlite3 \
  --days 36500
```

输出要点：

```
取证：库 /Users/robbs/Develpment/PartTimeJob/coding2api/data/backups/coding2api-20261217-231047.sqlite3（356352 字节，mtime 2026-12-18 07:10:47）
取证：usage_events=0 行 / usage_hourly=0 行 / usage_hourly_dim=0 行
各分组 0 行：本次条件没有命中 ok=0 的失败明细
结论：无数据·无法判定（empty_dataset，exit 3）
说明：…本次库内 log_events=500 行而三表全空，说明这份库只写过日志、没写过用量（本机库或只含日志的备份），不是生产数据——请由部署方在生产上重新取快照
```

- provider / model / error_type / days 分组：**0 行**（无候选处置项）
- 结论态：`empty_dataset`，**exit 3**

### 3.2 `scripts/cleanup_invalid_stats.py`

```bash
cd /Users/robbs/.rl-harness/worktrees/COD-292
uv run python scripts/cleanup_invalid_stats.py \
  --db /Users/robbs/Develpment/PartTimeJob/coding2api/data/backups/coding2api-20261217-231047.sqlite3
```

输出要点：

```
取证：库 /Users/robbs/Develpment/PartTimeJob/coding2api/data/backups/coding2api-20261217-231047.sqlite3（356352 字节，mtime 2026-12-18 07:10:47）
取证：usage_events=0 行 / usage_hourly=0 行 / usage_hourly_dim=0 行
没有命中白打判定（本上游对该模型无成功、另一上游有成功）的明细
结论：无数据·无法判定（empty_dataset，exit 3）
说明：…不是生产数据——请由部署方在生产上重新取快照
```

- 白打组（`invalid_request` 孤儿且另一上游有同模型成功）：**0 组**
- 结论态：`empty_dataset`，**exit 3**

## 4. 复核结论

- **该快照是否存在脏失败明细：无法判定。** 三表全空属一致的空数据集，`empty_dataset` / exit 3 是预期行为，不是脚本故障。
- **空库定性：「无数据」，不视为「已清理」，也不作为「无需清理」的依据。**
- **是否建议清理：暂不下结论。** 本机主库与三份备份都是「只写日志、不写用量」的非生产库，凭它们推不出生产上是否有待清理的失败明细。需由部署方在真正承载生产流量的实例上取快照后复跑：

```bash
uv run python scripts/backup_db.py                                  # 生产侧取一致性快照
uv run python scripts/purge_failure_stats.py --db <生产快照绝对路径> --days 36500
uv run python scripts/cleanup_invalid_stats.py --db <生产快照绝对路径>
```

把两次分组结果与结论态补记到本文件第 5 节，再据此决定是否在快照副本上 `--apply`。

## 5. 生产快照复跑待补记

| 项 | 待填 |
| --- | --- |
| 生产快照绝对路径 | （待部署方填写） |
| 生成时间 | （待填） |
| purge 分组结果（provider / error_type / days） | （待填） |
| purge 结论态 / 退出码 | （待填） |
| cleanup 白打组结果 | （待填） |
| cleanup 结论态 / 退出码 | （待填） |
| 是否建议清理 | （待填） |
