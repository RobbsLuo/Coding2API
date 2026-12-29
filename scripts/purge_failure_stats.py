#!/usr/bin/env python3
"""清理失败明细（`usage_events.ok = 0`），即「失败归因」面板的数据源。

背景：失败归因（`GET /api/stats/errors`）直接聚合**明细表**里 `ok=0` 的行，
没有独立表可清。想让面板归零，只能删明细。本脚本与
`cleanup_invalid_stats.py` 的区别：后者只删「跨上游白打」这一种保守判定，
本脚本按**显式过滤条件**删，用于「自己压测/联调打出来的一堆失败」这类
确认过没有诊断价值的数据。

判定（必须显式给条件之一，避免误删全部历史）：
  - `--provider`     只删该渠道
  - `--error-type`   只删该错误类型
  - `--days N`       只删最近 N 天（切点按整点**向上**对齐，按整天删除）
  - `--before T`     只删早于本地时刻 `T`（`YYYY-MM-DD HH:MM:SS`）的失败明细；
                     秒级切点，用于隔离「某次修复上线前」的历史误分类行
  - `--all`          只允许**预览**全部失败明细（只读）；实际清理必须显式指定
                     `--provider` 和 `--error-type`（再叠加 `--apply`），且不能
                     再叠加 `--days` / `--before`
成功行（`ok=1`）一律不动。

`content_rejected` 例外保护（COD-168）：这批行是内容拒绝的**逐行申诉凭证**
（真实归因在 `access_freezes`，明细行是取证依据，见 README「内容拒绝冻结」）。
凡本次删除**实际覆盖**到它都会在 stderr 打印警示行：判定不看命令行参数，而是看
预览分组里是否出现 `content_rejected`（所以 `--provider` / `--days` 命中同样在内）。
覆盖到 `content_rejected` 时 `--apply` 还要求 `--yes`；未给则退出码 2、0 删除。
显式 `--error-type content_rejected` 缺 `--yes` 在打开数据库前就拒绝（语义与旧版一致）。
`content_rejected` 明细默认永久保留（保留期任务 `purge_expired` 也不回收，
COD-358）；确需删除时输出会提示先确认数据库备份。
其余拒绝分支（`--provider` / `--days` 实际命中）需要先读库才能判定，所以判定
与预览一律走**只读**连接；只有 `--yes` 确认后才另开可写连接做备份与删除——
被拒绝的那次运行不留任何写痕迹（不 chmod、不改 mtime、不建 -wal/-shm）。

`--days` 的切点为什么按整点：`rollup_hourly` 对小时行是整行 REPLACE，只有
保证「仍有明细的小时保有全部明细」重算才精确。秒级切点会在一小时内只删掉
后半段明细，随后重算把该小时汇总写成「剩下的那一半」，被删部分永久丢失——
这正是 `StatsCollector.purge_expired` 把切点向上对齐到整点要规避的问题，本脚本
与之同口径（`aligned_cutoff`）。代价：明细最多多留 1 小时。

汇总同步：`usage_hourly` 与 `usage_hourly_dim` 都由明细重算
（`StatsCollector.rollup_hourly` 幂等），**重算范围只限本次删除覆盖的小时**
（`rollup_hourly(since=hours[0], until=hours[1] + 3600)`，见
`scripts/_common.sync_hourly`），区间外的汇总行一行都不碰。删除后再清掉这些
小时里不再有明细对应的孤儿行（两张表同口径），保证明细与汇总严格一致。
重算前的兜底校验（`sync_hourly_guarded`）：区间内「仍有明细、但条数少于现有
汇总 requests」的小时视为明细已被部分删除（历史保留期裁剪或旧版秒级切点
留下的偏差），该小时**跳过 REPLACE** 并打印 warning，保留原汇总而不是写入
残缺值。被跳过的小时列表会打印出来，并写进审计 `detail.skipped_hours`
（ISO8601 UTC 升序，无跳过为 `[]`）——这批小时的汇总没跟着明细变，事后核对
口径不能只靠 stdout；已删掉的明细无法还原，既有偏差不回填。
`usage_hourly_dim` 是失败趋势 `/api/stats/error-trend` 的唯一数据源，漏清会让
已删的失败数永久留着。只清这些小时是关键：小时汇总永久保留，而超出保留期的
明细已被 `purge_expired` 删掉，无条件清孤儿会把历史汇总一起删掉。
注意副作用：失败明细删掉后，该小时的 `requests` 会下降、成功率会「变好」——这是
删数据的必然结果，不是统计口径变了。

执行顺序（禁止直连生产库预览/删除，这是唯一排查路径）：
    1. 取生产一致性快照：`python3 scripts/backup_db.py`（部署方运维步骤）
    2. 只用快照做只读预览（`--db <快照>`），按 provider / model / error_type
       分组给出行数与最早/最晚时间：
       `python3 scripts/purge_failure_stats.py --db <快照> --provider qoder`
    3. 按 provider / model / error_type 分组判断有没有脏数据，人工确认后才
       在快照副本上加 `--apply` 执行
本机空库（或仅含 log_events 的备份）预览出「各分组 0 行」/ `usage_events=0 行`
只记为「空数据集·无法判定」（`empty_dataset`，exit 3），只是基线证据——既不
等于「无需清理」，**也不得当作「已清理」的依据**；快照数据补齐后按同一路径重跑。

结论三态与退出码（三个清理脚本共用，见 `scripts/_common.py`）：
    empty_dataset  无数据·无法判定  exit 3   三表（usage_events / usage_hourly /
                                            usage_hourly_dim）全空，本机空库证明
                                            不了任何清理结论
    no_matches     有数据·无需清理  exit 0   有数据，本次条件一行未命中（且取值合法）
    invalid_arg    参数取值无效      exit 2   开库后（数据集非空）校验：--provider
        不在库内 DISTINCT provider 里，或 --error-type 不在
        CONTROLLED_ERROR_TYPES 白名单里（拼错就是这一类，绝不能读成「已清理」）；
        库为空时优先报 empty_dataset（exit 3），取值问题降级为说明行
    matches        有待清理行      exit 4   有数据且有待删行（预览与执行均如此）
每次运行先做只读取证：打印所连库绝对路径、文件大小、mtime 与三表行数，再给
结论行；空库与无匹配路径一律不写 `audit_events`。
无法覆盖整小时的小时不会被重算（汇总保持原值，只打 warning）；已删掉的明细
无法还原，这些小时的历史偏差需运维自行评估。

用法：
    python3 scripts/purge_failure_stats.py --provider qoder       # 预览
    python3 scripts/purge_failure_stats.py --provider qoder --apply
    python3 scripts/purge_failure_stats.py --all                  # 预览全部失败明细
    python3 scripts/purge_failure_stats.py --provider raccoon --error-type account_restricted \
        --apply                                                   # 显式指定条件清理
    python3 scripts/purge_failure_stats.py --db PATH ...
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._common import (  # noqa: E402
    HOUR_TABLES,
    STATE_EMPTY,
    audit_detail,
    backup,
    conclusion_state,
    doomed_groups,
    empty_dataset_note,
    evidence,
    hour_range,
    insert_audit_event,
    iso_hours,
    partial_hours,
    print_conclusion,
    report_invalid_args,
    sync_hourly_guarded,
    ts_window,
    validate_state,
)
from src.audit.actions import ACTION_STATS_PURGE_FAILURE  # noqa: E402
from src.db.conn import Database  # noqa: E402
from src.stats.collector import CONTROLLED_ERROR_TYPES  # noqa: E402
from src.stats.query import CONTENT_REJECTED_ERROR_TYPE  # noqa: E402

# 汇总表：孤儿清理与残缺校验都要两张表同口径（dim 表是失败趋势的唯一数据源）。
# 与 `_common.HOUR_TABLES` 同源，别名保留是为了既有测试与调用点的可读性。
_HOUR_TABLES = HOUR_TABLES


def aligned_cutoff(raw_ts: int) -> int:
    """把切点向上对齐到整点（与 `StatsCollector.purge_expired` 同口径）。

    不对齐就会在一小时内只删掉后半段明细，随后 rollup 的整行 REPLACE 把该
    小时汇总覆盖成「剩下的那一半」，被删部分永久丢失（明细已删无法还原）。
    切点本身就落在整点时再上取一小时：宁可多留一小时明细，也不切分任何小时。
    """
    return (raw_ts // 3600 + 1) * 3600


def _parse_before_ts(text: str) -> int:
    """本地时间 `YYYY-MM-DD HH:MM:SS` → unix 秒（与面板/`failure_baseline` 同口径）。"""
    try:
        return int(time.mktime(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timetuple()))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--before 时间格式应为 YYYY-MM-DD HH:MM:SS：{text!r}") from exc


def _filters(*, provider: str | None, error_type: str | None,
             days: int | None, before: int | None,
             now: int) -> tuple[str, list[object]]:
    """构造 `ok=0` 之外的过滤条件（只允许 AND 收窄）。"""
    clauses = ["ok = 0"]
    params: list[object] = []
    if provider is not None:
        clauses.append("provider = ?")
        params.append(provider)
    if error_type is not None:
        clauses.append("error_type = ?")
        params.append(error_type)
    if days is not None:
        # now 由调用方一次性给出（main 取一次）：预览与删除必须同一时间基准。
        # 切点向上对齐到整点：秒级切点会在一小时内只删后半段明细。
        params.append(aligned_cutoff((now if now is not None else int(time.time()))
                                     - days * 86400))
        clauses.append("ts >= ?")
    if before is not None:
        # 秒级上界（严格小于）：隔离修复上线时点前后的归因，不切分整点。
        clauses.append("ts < ?")
        params.append(before)
    return " AND ".join(clauses), params


def failure_groups(conn, *, provider: str | None = None,
                   error_type: str | None = None, days: int | None = None,
                   before: int | None = None,
                   now: int | None = None,
                   ) -> list[tuple[str, str, str | None, int, int, int]]:
    """待删分组：`(provider, model, error_type, 条数, 最早时刻, 最晚时刻)`，按条数降序。"""
    where, params = _filters(provider=provider, error_type=error_type,
                             days=days, before=before, now=now)
    rows = conn.execute(
        f"SELECT provider, model, error_type, COUNT(*) AS n, "
        f"MIN(ts) AS first_ts, MAX(ts) AS last_ts "
        f"FROM usage_events WHERE {where} "
        f"GROUP BY provider, model, error_type ORDER BY n DESC, provider, model",
        params).fetchall()
    return [(row[0], row[1], row[2], int(row[3]), int(row[4]), int(row[5]))
            for row in rows]


def delete_groups(conn, *, provider: str | None = None,
                  error_type: str | None = None, days: int | None = None,
                  before: int | None = None,
                  now: int) -> int:
    """按同一组条件删除失败明细，返回删除条数。"""
    where, params = _filters(provider=provider, error_type=error_type,
                             days=days, before=before, now=now)
    return conn.execute(f"DELETE FROM usage_events WHERE {where}", params).rowcount


def groups_hit_content_rejected(groups) -> bool:
    """预览分组里是否**实际**命中 `content_rejected` 行。

    `--provider` / `--days` 的条件（`ok=0 AND provider=?` / `ok=0 AND ts>=?`）同样
    覆盖这批申诉凭证，只看命令行参数会静默删掉它；以预览分组为准才是真命中。
    """
    return any(group[2] == CONTENT_REJECTED_ERROR_TYPE for group in groups)


def _known_providers(conn) -> set[str]:
    """库内现有渠道（`SELECT DISTINCT provider`），用作 `--provider` 的校验集。

    不硬编码渠道名单：上游新增渠道时脚本不会误判为「参数错」；库为空则集合为空，
    此时 main 优先报 empty_dataset（exit 3），取值问题只作说明行保留（COD-247）。
    """
    return {row[0] for row in conn.execute(
        "SELECT DISTINCT provider FROM usage_events")}


def invalid_arg_note(*, provider: str | None, error_type: str | None,
                     known_providers: set[str]) -> str:
    """返回非法参数的说明（一次列全）；全部合法返回空串。

    `--error-type` 对照 `CONTROLLED_ERROR_TYPES` 白名单（NULL/未上报分组由不带该
    参数覆盖，不在此校验）；匹配严格全等，不做大小写折叠或前缀/模糊匹配。
    """
    problems = []
    if provider is not None and provider not in known_providers:
        problems.append(
            f"--provider {provider!r} 不在库内现有渠道里"
            f"（{'/'.join(sorted(known_providers)) or '库内 usage_events 无任何数据'}）")
    if error_type is not None and error_type not in CONTROLLED_ERROR_TYPES:
        problems.append(
            f"--error-type {error_type!r} 不在白名单里"
            f"（{'/'.join(sorted(CONTROLLED_ERROR_TYPES))}）")
    return "；".join(problems)


def _open_read_only(db_path: Path) -> Database:
    """判定/预览专用连接，被拒绝的那次运行不留任何写痕迹（COD-225）。

    只读连接若走 `mode=ro` 而库仍是 WAL 模式，SQLite 仍会创建 `-shm`/`-wal`
    边车文件——对生产快照就是可观察的写痕迹。`immutable=1` 声明文件不会被
    并发修改，SQLite 于是不取锁、不建边车。本脚本判定完要么退出、要么关掉
    只读连接再另开可写连接，没有并发写者，语义成立。
    """
    database = Database(db_path, read_only=True)
    # 实例级覆盖建连 URI：不改 Database 的公共语义，只改本脚本的打开方式。
    database._connect_uri = (  # noqa: SLF001
        lambda: f"file:{db_path.resolve()}?mode=ro&immutable=1")
    return database


def warn_content_rejected() -> None:
    """删除前警示：这批明细是申诉凭证、删了不可恢复，但计数侧仍在。

    走 stderr，不污染 stdout 的「共 N 条失败明细」计数输出（便于管道/日志分离）。
    """
    print("warning: 本次删除覆盖 content_rejected 明细——它们是内容拒绝的逐行申诉"
          "凭证（真实归因记在 access_freezes），默认永久保留，明细一旦删除不可"
          "恢复；确需删除请先确认数据库备份。"
          "access_freezes 计数仍保留，不受本次删除影响。", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="清理失败明细（失败归因数据源）",
        # 巡检口径写进 --help：运维现场只读得到 help，读不到本文件开头的 docstring。
        epilog=(
            "巡检口径（唯一路径，禁止直连生产库）：\n"
            "  1. 取生产一致性快照：uv run python scripts/backup_db.py\n"
            "  2. 只用快照只读预览：--db <快照> [--provider ...]，按 provider /\n"
            "     model / error_type 分组给出行数与最早/最晚时间\n"
            "  3. 人工确认后，才在快照副本上加 --apply 执行\n"
            "\n"
            "注意：删除会永久改写小时汇总与成功率历史、救援数（failures−rescued）不可恢复。\n"
            "结论三态与退出码：\n"
            "  empty_dataset  无数据·无法判定  exit 3  三表（usage_events /\n"
            "      usage_hourly / usage_hourly_dim）全空，本机空库证明不了任何清理\n"
            "      结论（≠ 脚本故障，也不等于「无需清理」）\n"
            "  no_matches     有数据·无需清理  exit 0  有数据，本次条件一行未命中\n"
            "  invalid_arg    参数取值无效      exit 2  --provider 不在库内\n"
            "      DISTINCT provider 里，或 --error-type 不在白名单\n"
            "      （CONTROLLED_ERROR_TYPES）里；拼错即此类，不读成「已清理」。\n"
            "      库为空时优先 empty_dataset（exit 3），取值问题只进说明行\n"
            "  matches        有待清理行      exit 4  有数据且有待删行（预览与\n"
            "      --apply 均如此）\n"
            "预览出「各分组 0 行」/「usage_events=0 行」只记为空数据集·无法判定，\n"
            "不得当作「已清理」的依据。空库时说明行会附 log_events 行数：它有行\n"
            "而三表全空即「只写过日志、没写过用量」的本机库/备份，不是生产数据。\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db", help="SQLite 路径（默认 DATA_DIR/coding2api.sqlite3）")
    parser.add_argument("--provider", help="只删该渠道的失败明细")
    parser.add_argument("--error-type", dest="error_type",
                        help="只删该错误类型的失败明细")
    parser.add_argument("--days", type=int,
                        help="只删最近 N 天的失败明细；切点按整点向上对齐、"
                             "按整天删除（不切分任何小时）")
    parser.add_argument("--before", type=_parse_before_ts, metavar="T",
                        help="只删早于本地时刻 T（YYYY-MM-DD HH:MM:SS）的失败明细；"
                             "秒级切点，用于隔离修复上线前的历史误分类行")
    parser.add_argument("--all", action="store_true",
                        help="只读预览全部失败明细（不能与 --apply 叠加；"
                             "实际清理必须显式指定 --provider 和 --error-type）")
    parser.add_argument("--yes", action="store_true",
                        help="二次确认：--error-type content_rejected（申诉凭证，"
                             "没有它退出码 2）")
    parser.add_argument("--apply", action="store_true", help="实际删除（默认只预览）")
    parser.add_argument("--state",
                        help="仅用于 CI/巡检自检结论态映射（本脚本另有筛选参数必填"
                             "校验）：可选 empty_dataset / no_matches / matches / "
                             "invalid_arg，其它取值报 invalid_arg（exit 2）；与库内"
                             "数据筛选无关、不触发开库，但取值校验排在筛选参数必填"
                             "校验之后——缺筛选参数先报用法错误")
    args = parser.parse_args(argv)

    # 顺序即语义（COD-260）：先查「筛选参数给了没」，再查 `--state` 取值。
    # 反过来的话，`--state matches` 但一个筛选参数都没给，会退出 2 + invalid_arg
    # 结论行，与「--state 拼错」逐字同形，巡检读日志分不清是哪一类参数问题。
    if not (args.all or args.provider or args.error_type or args.days
            or args.before is not None):
        parser.error("必须给出 --provider / --error-type / --days / --before / --all 之一")
    if args.days is not None and args.days <= 0:
        parser.error("--days 必须为正整数")
    if args.state is not None:
        state_code = validate_state(args.state)
        if state_code is not None:
            return state_code
    if args.all and (args.provider or args.error_type or args.days
                     or args.before is not None):
        # --all 写着「无条件删全部」，叠加收窄条件会静默只删一部分
        parser.error("--all 不能与 --provider / --error-type / --days 叠加")
    if args.all and args.apply:
        parser.error("--all 只允许预览；实际清理必须显式指定 --provider 和 "
                     "--error-type（避免误删全部历史失败）")

    # content_rejected 是申诉凭证：显式指定时先要求 --yes——与命中数据无关的硬拒绝，
    # 放在打开数据库之前，没有二次确认就一个字节都不写。其余命中判定要读库，
    # 无法前置，所以下面先用只读连接判定与预览（见 `_open_read_only`）。
    # 警示行不在这里打：那样空库/零命中的 `--all` 也会报「本次删除覆盖 ……」，
    # 与「警示了必然等于将被删」矛盾。改为拿到命中 groups 后再打（见下方）。
    if args.error_type == CONTENT_REJECTED_ERROR_TYPE and not args.yes:
        parser.error("--error-type content_rejected 需要 --yes 二次确认"
                     "（这批明细是内容拒绝的申诉凭证）")

    # 时间基准只取一次：预览与 --apply 之间不再重复采样，秒级漂移会改变命中的行。
    now = int(time.time())

    from src.config import load_settings

    db_path = Path(args.db) if args.db else Path(load_settings().db_path)
    if not db_path.is_file():
        parser.error(f"数据库不存在: {db_path}")

    # 判定与预览一律只读：mode=ro + immutable URI，不建 WAL/SHM、不 chmod、不写库。
    # `--apply` 也走这条路：命中 content_rejected 而缺 `--yes` 时在下面退出码 2，
    # 此时可写连接还没构造，拒绝路径不留任何可观察写痕迹。
    database = _open_read_only(db_path)
    conn = database.connect()
    # 先取证再看命中：把「看的是哪个库、三表各几行」摊在结论行前面。
    counts = evidence(conn, db_path)
    # 取值校验必须在任何清理判定之前（COD-238）：拼错的取值此前与「没脏数据」
    # 逐字同形、同退出码，巡检会把参数打错读成「失败归因已清理干净」。
    problems = invalid_arg_note(provider=args.provider, error_type=args.error_type,
                                known_providers=_known_providers(conn))
    # 空库优先 empty_dataset（COD-247）：没取到数据就谈不上「参数打错」，
    # --provider 的取值问题降级成说明行，退出码仍是 3，巡检才分得清两种状态。
    if not any(counts.values()):
        note = empty_dataset_note(conn, counts)
        if problems:
            note = f"{note}；{problems}"
        database.close()
        print(f"目标库: {db_path}")
        print(f"时间基准 now={now}（{time.strftime('%Y-%m-%d %H:%M:%S',
                                                  time.localtime(now))}）")
        print("各分组 0 行：本次条件没有命中 ok=0 的失败明细")
        return print_conclusion(STATE_EMPTY, note)
    if problems:
        database.close()
        return report_invalid_args(problems)
    groups = failure_groups(conn, provider=args.provider,
                            error_type=args.error_type, days=args.days,
                            before=args.before, now=now)
    print(f"目标库: {db_path}")
    print(f"时间基准 now={now}（{time.strftime('%Y-%m-%d %H:%M:%S',
                                              time.localtime(now))}）")
    if not groups:
        # 空结果不是「无需清理」的结论：本机空库/仅 log_events 的备份只是基线证据。
        print("各分组 0 行：本次条件没有命中 ok=0 的失败明细")
        return print_conclusion(
            conclusion_state(counts, matched=False),
            empty_dataset_note(conn, counts),
        )
    for provider, model, error_type, count, first_ts, last_ts in groups:
        first = time.strftime("%Y-%m-%d %H:%M", time.localtime(first_ts))
        last = time.strftime("%Y-%m-%d %H:%M", time.localtime(last_ts))
        print(f"  {provider:<14} {model:<24} {error_type or '(未上报)':<22} "
              f"x{count:<4} {first} ~ {last}")
    total = sum(group[3] for group in groups)
    print(f"共 {total} 条失败明细（{len(groups)} 组）")

    # 实际命中判定：`--provider` / `--days` 也会覆盖到申诉凭证，不能只看参数。
    # 放在删除之前、与预览同一份 groups，所以「警示了」必然等于「将被删」。
    if groups_hit_content_rejected(groups):
        warn_content_rejected()
        if args.apply and not args.yes:
            parser.error("本次筛选命中 content_rejected 明细，需要 --yes 二次确认"
                         "（这批明细是内容拒绝的申诉凭证，删除不可恢复）")
    exit_code = print_conclusion(conclusion_state(counts, matched=True))

    if not args.apply:
        print("预览模式，未修改数据库；确认无误后加 --apply 执行")
        return exit_code

    # 到这里二次确认已经过了：关掉只读连接，另开可写连接做备份与删除。
    # 顺序与旧版一致（备份在前、删除在后），只是换了一条连接。
    database.close()
    database = Database(db_path)
    conn = database.connect()
    target = backup(db_path)
    # 先取区间再删：删完就查不出自己动过哪些小时了
    # 与预览同一个 now、同一组条件：预览命中的行就是将被删的行。
    where, params = _filters(provider=args.provider, error_type=args.error_type,
                             days=args.days, before=args.before, now=now)
    hours = hour_range(conn, where, params)
    doomed = {table: doomed_groups(conn, where, params, table)
              for table in _HOUR_TABLES}
    # 审计证据先按预览同一份 groups 摘出来：删完就查不出「命中了哪些分组」。
    audit_groups = [{"key": [provider, model, error_type], "deleted": count}
                    for provider, model, error_type, count, _first, _last
                    in groups]
    since = (aligned_cutoff(now - args.days * 86400)
             if args.days is not None else None)
    window = ts_window(days=args.days, since=since,
                       first_ts=min(group[4] for group in groups),
                       last_ts=max(group[5] for group in groups))
    deleted = delete_groups(conn, provider=args.provider,
                            error_type=args.error_type, days=args.days,
                            before=args.before, now=now)
    # 被跳过的小时必须在重算前算出来：`sync_hourly` 内部 rollup 走
    # `DbAdapter.transaction`，退出时 commit——审计放在它后面就落在删除事务之外，
    # 写审计失败时删除已提交。所以顺序是：删明细 → 算出 unsafe → 写审计（带
    # skipped_hours，与删除同事务并**立即 commit**）→ 重算（复用同一份 unsafe 清单）。
    # 先 commit 是必须的：rollup 的 `transaction()` 在「深度 0 且连接已在事务里」
    # 时不会重新 BEGIN，失败就 `rollback()` 整条连接——审计还挂在那条事务里就会被
    # 一起抹掉（实测 audit_events 0 行，recompute_error 也没地方落）。提交之后
    # rollup 的回滚只影响它自己，删除与审计留下，失败再 UPDATE 补标记。
    # 否则这批「汇总没跟着明细变」的小时只留在 stdout，审计里看不出汇总没同步。
    skipped = partial_hours(conn, hours, doomed)
    detail = audit_detail(
        script="purge_failure_stats", db_path=db_path, backup_path=target,
        now=now, deleted=deleted,
        filter={"all": args.all, "provider": args.provider,
                "error_type": args.error_type, "days": args.days,
                "before": args.before},
        groups=audit_groups, window=window, skipped_hours=iso_hours(skipped))
    # 与删除同事务：删除或审计任一失败都整体回滚，库里不留半条痕迹。
    event_id = insert_audit_event(
        conn, script="purge_failure_stats", action=ACTION_STATS_PURGE_FAILURE,
        now=now, detail=detail)
    conn.commit()
    try:
        sync_hourly_guarded(conn, hours, doomed, skipped)
    except BaseException as exc:
        # 重算失败删除不回滚（上面已 commit），所以审计必须留下失败标记，
        # 否则事后看到的是一条「删除成功」却没有汇总同步结论的事件。
        detail["recompute_error"] = f"{type(exc).__name__}: {exc}"
        conn.execute("UPDATE audit_events SET detail = ? WHERE id = ?",
                     (json.dumps(detail, ensure_ascii=False), event_id))
        conn.commit()
        raise
    conn.commit()
    # 打印同一个 now：人可直接把这两个数与预览的「共 N 条」对齐核对。
    print(f"已删除 {deleted} 条明细（时间基准 now={now}，预览命中 {total} 条），"
          f"小时汇总已同步（备份: {target}；审计已写入）")
    if groups_hit_content_rejected(groups):
        print("注意：content_rejected 明细已删除且不可恢复（申诉只能靠上面的备份）；"
              "access_freezes 计数仍保留，未被本次删除清除")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
