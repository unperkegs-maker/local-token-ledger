"""Run with python -m token_ledger from the project directory."""
import argparse
import csv
import hashlib
import os
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

from . import claude, codex, copilot_cli, vscode
from .core import METRICS, Stats
from .reconcile import select_rows


SOURCES = {"vscode-copilot": vscode, "copilot-cli": copilot_cli, "codex": codex, "claude-code": claude}
COLUMNS = ("timestamp", "source", "record_kind", "session_id", "workspace", "model", "input_basis", *METRICS, "aggregation_status")


def _arguments():
    parser = argparse.ArgumentParser(description="端末内の実測トークンを CSV に出力します。")
    parser.add_argument("-o", "--output", type=Path, required=True, help="出力先の .csv ファイル")
    parser.add_argument("--view", choices=("auto", "details", "sessions"), default="auto",
                        help="auto: 重複を除いて選択 / details: 呼び出し・要求の明細 / sessions: 記録されたセッション合計")
    for name in SOURCES:
        parser.add_argument("--" + name, type=Path, action="append", metavar="PATH",
                            help="このツールのログの場所を指定（複数回指定可）")
    return parser


def _paths(args, parser):
    custom = any(getattr(args, name.replace("-", "_")) for name in SOURCES)
    roots = {}
    target = args.output.expanduser()
    if target.suffix.lower() != ".csv" or target.is_symlink():
        parser.error("出力先には通常の .csv ファイルを指定してください。")
    for name, adapter in SOURCES.items():
        given = getattr(args, name.replace("-", "_"))
        paths = (given or []) if custom else adapter.default_roots()
        roots[name] = []
        for item in paths:
            path = item.expanduser().resolve()
            if custom and not path.exists():
                parser.error(f"{name} の指定した入力が見つかりません。")
            if path.is_dir() and target.resolve().is_relative_to(path):
                parser.error("出力先は入力ログのディレクトリの外に指定してください。")
            if path == target.resolve():
                parser.error("入力と出力に同じファイルは指定できません。")
            if path.exists() and path not in roots[name]:
                roots[name].append(path)
    return roots, target


def _read(roots, stats):
    for name, paths in roots.items():
        adapter = SOURCES[name]
        if hasattr(adapter, "parse_many"):
            yield from adapter.parse_many(paths, stats)
        else:
            for path in paths:
                yield from adapter.parse(path, stats)


def _text_cell(value):
    if value is None:
        return ""
    # A spreadsheet should treat the recorded model or workspace as text.
    if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        value = "'" + value
    return value.encode("utf-8", errors="replace").decode("utf-8")


def _write(target, rows):
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", delete=False,
                                         dir=target.parent, prefix=".token-ledger-", suffix=".tmp") as stream:
            temp = Path(stream.name)
            writer = csv.writer(stream)
            writer.writerow(COLUMNS)
            for r in rows:
                identity = f"{r.source}\0{r.session}".encode("utf-8", errors="surrogatepass")
                session_id = hashlib.sha256(identity).hexdigest()[:32]
                writer.writerow((r.timestamp, r.source, r.kind, session_id, _text_cell(r.workspace),
                                 _text_cell(r.model), r.input_basis, *(getattr(r, f) for f in METRICS),
                                 r.aggregation_status))
        os.replace(temp, target)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _report(rows, stats):
    print(f"CSV に {len(rows)} 行出力しました。")
    groups = defaultdict(list)
    for row in rows:
        if row.aggregation_status == "counted":
            groups[(row.source, row.input_basis)].append(row)
    for (source, basis), group in sorted(groups.items()):
        values = []
        for field, label in zip(METRICS, ("入力", "出力", "キャッシュ読込", "キャッシュ書込")):
            measured = [getattr(r, field) for r in group if getattr(r, field) is not None]
            value = f"{sum(measured):,}" if measured else "欠測"
            if 0 < len(measured) < len(group):
                value += f"（記録あり {len(measured)}/{len(group)} 行）"
            values.append(f"{label} {value}")
        print(f"{source} ({basis})  " + "  ".join(values))
    if stats.unresolved_details or stats.partial_totals:
        print(f"警告：Copilot は部分集計です。重複を判定できない明細 {stats.unresolved_details} 件、"
              f"照合できない累計 {stats.partial_totals} 件。小計には counted 行だけを使用しています。",
              file=sys.stderr)
    if stats.skipped or stats.conflicting_records:
        print(f"読取時のスキップ {stats.skipped} 件（SQLite の未確定ログ {stats.busy_databases} 件を含む）、"
              f"重複間の値の矛盾 {stats.conflicting_records} 件。", file=sys.stderr)


def main(argv=None):
    parser = _arguments()
    args = parser.parse_args(argv)
    stats = Stats()
    try:
        roots, output = _paths(args, parser)
        rows = select_rows(_read(roots, stats), args.view, stats)
        _write(output, rows)
    except OSError as exc:
        print(f"入出力に失敗しました（{type(exc).__name__}）。", file=sys.stderr)
        return 1
    _report(rows, stats)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
