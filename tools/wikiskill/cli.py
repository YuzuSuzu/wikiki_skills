# tools/wikiskill/cli.py
"""CLI の入口。出力は JSON（--pretty で整形）。終了コードは 成功 0 / 検査の不合格 1 / 使い方の誤り 2。"""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import logging.handlers
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import lint, manage, ops, privacy, scan
from .config import Config, load_config
from .skills import SkillResolver, skills_hash
from .sources import known_types
from .util import CheckFailed, UsageError, parse_date, parse_user_time

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
# 道具のログの保持日数。優先順は 環境変数 LOG_RETENTION_DAYS → 設定の log_retention_days → この値
DEFAULT_LOG_RETENTION_DAYS = int(os.getenv('LOG_RETENTION_DAYS', '3')) if os.getenv('LOG_RETENTION_DAYS', '3').isdigit() else 3
# 無人実行で使えるのは、読むだけのこの 4 本（断る一覧ではなく、許す一覧にしてある）
UNATTENDED_COMMANDS = ('status', 'review-due', 'lint', 'validate-proposal')
# 無人実行では、場所や日付を差し替える引数も受け付けない（作業ツリーと raw の外を触らせないため）
UNATTENDED_REFUSED_OPTIONS = ('repo', 'raw', 'config', 'today')
WORKTREES_DIR = '.worktrees'
LOGGER = logging.getLogger('wikiskill')
LOGGER.addHandler(logging.NullHandler())


def is_unattended() -> bool:
    """無人実行か。バッチが環境変数で知らせる。保険として、道具が作業ツリーの下から起動されたときも無人として扱う。"""
    if os.environ.get('WIKISKILL_UNATTENDED') == '1':
        return True
    places = (Path(__file__).resolve(), Path.cwd().resolve())
    return any(WORKTREES_DIR in place.parts for place in places)


def _refuse_unattended(args: argparse.Namespace) -> None:
    """無人実行で許していないサブコマンドと引数を断る。"""
    if args.command not in UNATTENDED_COMMANDS:
        raise UsageError('無人実行では %s を使えません（使えるのは %s だけです）' % (
            args.command, '・'.join(UNATTENDED_COMMANDS)))
    given = ['--' + name for name in UNATTENDED_REFUSED_OPTIONS if hasattr(args, name)]
    if given:
        raise UsageError('無人実行では %s を指定できません' % '・'.join(given))


class _JsonFormatter(logging.Formatter):
    """ログ 1 行を JSON にする（timestamp・level・message と、あれば追加の項）。"""

    def format(self, record: logging.LogRecord) -> str:
        """LogRecord を JSON の 1 行にする。"""
        item: dict[str, Any] = {
            'timestamp': datetime.datetime.fromtimestamp(record.created).astimezone().isoformat(timespec='seconds'),
            'level': record.levelname, 'message': record.getMessage()}
        item.update(getattr(record, 'fields', {}))
        return json.dumps(item, ensure_ascii=False)


def _open_log(repo: Path, retention_days: int) -> logging.Handler | None:
    """logs/wikiskill.log に日次ローテーションで書く。書けない場所なら、ファイルには残さない。"""
    try:
        (repo / 'logs').mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.TimedRotatingFileHandler(
            repo / 'logs' / 'wikiskill.log', when='midnight', backupCount=retention_days,
            encoding='utf-8', delay=True)
    except OSError:
        return None
    handler.setFormatter(_JsonFormatter())
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False
    return handler


class _Context:
    """サブコマンドに渡す、解決済みの場所と設定。"""

    def __init__(self, args: argparse.Namespace) -> None:
        """引数から、リポジトリ・raw・設定ファイルの場所と今日の日付を決める。"""
        self.args = args
        default_repo = Path(__file__).resolve().parents[2]
        self.repo: Path = Path(getattr(args, 'repo', None) or default_repo).resolve()
        raw = getattr(args, 'raw', None) or os.environ.get('WIKISKILL_RAW')
        self.raw: Path = Path(raw).resolve() if raw else self.repo / 'raw'
        self.config_path: Path = Path(getattr(args, 'config', None) or self.repo / 'config' / 'wikiskill.json')
        today = getattr(args, 'today', None)
        parsed = parse_date(today) if today else datetime.date.today()
        if parsed is None:
            raise UsageError('--today は YYYY-MM-DD で指定してください')
        self.today: datetime.date = parsed
        self.commit: bool = not getattr(args, 'no_commit', False)
        self._cfg: Config | None = None

    @property
    def cfg(self) -> Config:
        """設定（最初に使うときに読み、検査する）。"""
        if self._cfg is None:
            self._cfg = load_config(self.config_path, self.repo, known_types())
        return self._cfg


# ---------------------------------------------------------------- サブコマンド

def _cmd_scan(ctx: _Context) -> dict[str, Any]:
    """scan: ログを読み、エピソードと手がかりを数える。"""
    a = ctx.args
    return scan.run_scan(ctx.raw, ctx.cfg, parse_user_time(a.since) if a.since else None,
                         parse_user_time(a.until) if a.until else None, a.run)


def _cmd_sample(ctx: _Context) -> dict[str, Any]:
    """sample: 抜粋を作り、対象スキルの本文を写す。"""
    return scan.run_sample(ctx.raw, ctx.cfg, ctx.today, ctx.args.run)


def _cmd_lint(ctx: _Context) -> dict[str, Any]:
    """lint: Wiki の形を検査する。"""
    return lint.run_lint(ctx.repo, ctx.cfg)


def _cmd_guard(ctx: _Context) -> dict[str, Any]:
    """guard: 私的情報の検査に当たった変更を元に戻す。"""
    return privacy.run_guard(ctx.repo, ctx.cfg)


def _cmd_privacy(ctx: _Context) -> dict[str, Any]:
    """privacy: 追跡対象の全ファイルを検査する。"""
    return privacy.run_privacy(ctx.repo, ctx.cfg)


def _cmd_validate(ctx: _Context) -> dict[str, Any]:
    """validate-proposal: 提案を検査する。"""
    return ops.validate_proposal(ctx.repo, ctx.raw, ctx.cfg, ctx.args.id, ctx.args.against, ctx.args.run)


def _cmd_apply(ctx: _Context) -> dict[str, Any]:
    """apply: 提案を採用してスキルに当てる。"""
    return ops.apply_proposal(ctx.repo, ctx.raw, ctx.cfg, ctx.args.id, ctx.today, ctx.args.reason or '', ctx.commit)


def _cmd_reject(ctx: _Context) -> dict[str, Any]:
    """reject: 提案を見送る。"""
    return ops.reject_proposal(ctx.repo, ctx.cfg, ctx.args.id, ctx.args.reason, ctx.today, ctx.commit)


def _cmd_rollback(ctx: _Context) -> dict[str, Any]:
    """rollback: 適用済みの提案を取り消す。"""
    return ops.rollback_proposal(ctx.repo, ctx.cfg, ctx.args.id, ctx.today, ctx.args.force,
                                 ctx.args.reason or '', ctx.commit)


def _cmd_review_due(ctx: _Context) -> dict[str, Any]:
    """review-due: 見直し期限を過ぎた提案を並べる。"""
    due = ops.review_due(ctx.repo, ctx.today, ctx.args.all)
    return {'ok': True, 'today': ctx.today.isoformat(), 'count': len(due), 'due': due}


def _cmd_record_review(ctx: _Context) -> dict[str, Any]:
    """record-review: 見直しの結果を台帳に追記する。"""
    a = ctx.args
    return ops.record_review(ctx.repo, ctx.cfg, a.id, a.verdict, a.note or '', ctx.today, a.force, ctx.commit)


def _cmd_feedback(ctx: _Context) -> dict[str, Any]:
    """feedback: 事故報告・満足度を追記する。"""
    a = ctx.args
    return manage.feedback(ctx.repo, ctx.cfg, a.host, a.skill, a.verdict, a.note, ctx.today, a.scope, a.session,
                           ctx.commit)


def _cmd_answer(ctx: _Context) -> dict[str, Any]:
    """answer: 質問に回答する。"""
    return manage.answer(ctx.repo, ctx.raw, ctx.cfg, ctx.args.id, ctx.args.text, ctx.today, ctx.args.revise,
                         ctx.commit)


def _cmd_archive(ctx: _Context) -> dict[str, Any]:
    """archive: パターンを archive へ移す。"""
    return manage.archive(ctx.repo, ctx.args.id, ctx.today, ctx.commit)


def _cmd_commit_state(ctx: _Context) -> dict[str, Any]:
    """commit-state: 「どこまで読んだか」を進める。"""
    return scan.commit_state(ctx.raw, ctx.args.run)


def _cmd_status(ctx: _Context) -> dict[str, Any]:
    """status: 利用者の判断が要るものと、前回の実行を出す。"""
    return manage.status(ctx.repo, ctx.raw, ctx.cfg, ctx.today)


def _cmd_skills_hash(ctx: _Context) -> dict[str, Any]:
    """skills-hash: スキルの置き場のハッシュの一覧を出す。"""
    return skills_hash(SkillResolver(ctx.cfg))


COMMANDS: dict[str, Callable[[_Context], dict[str, Any]]] = {
    'scan': _cmd_scan, 'sample': _cmd_sample, 'lint': _cmd_lint, 'guard': _cmd_guard, 'privacy': _cmd_privacy,
    'validate-proposal': _cmd_validate, 'apply': _cmd_apply, 'reject': _cmd_reject, 'rollback': _cmd_rollback,
    'review-due': _cmd_review_due, 'record-review': _cmd_record_review, 'feedback': _cmd_feedback,
    'answer': _cmd_answer, 'archive': _cmd_archive, 'commit-state': _cmd_commit_state, 'status': _cmd_status,
    'skills-hash': _cmd_skills_hash,
}


# ---------------------------------------------------------------- 引数

def _common_parser() -> argparse.ArgumentParser:
    """全サブコマンドが受ける引数。サブコマンドの前にも後ろにも書ける。"""
    common = argparse.ArgumentParser(add_help=False)
    suppress = argparse.SUPPRESS
    common.add_argument('--repo', default=suppress, help='Wiki のあるリポジトリ（既定はスクリプトの 2 つ上）')
    common.add_argument('--raw', default=suppress, help='raw の場所（既定は <repo>/raw。環境変数 WIKISKILL_RAW でも指定できる）')
    common.add_argument('--config', default=suppress, help='設定ファイル（既定は <repo>/config/wikiskill.json）')
    common.add_argument('--pretty', action='store_true', default=suppress, help='JSON を整形して出す')
    common.add_argument('--today', default=suppress, help=argparse.SUPPRESS)
    return common


def build_parser() -> argparse.ArgumentParser:
    """引数の定義。"""
    common = _common_parser()
    parser = argparse.ArgumentParser(prog='wikiskill', parents=[common],
                                     description='利用ログからスキルのパターンを Wiki に貯め、修正案を出す道具')
    sub = parser.add_subparsers(dest='command', metavar='<サブコマンド>')

    def add(name: str, help_text: str, interactive: bool = False) -> argparse.ArgumentParser:
        """サブコマンドを 1 つ足す。interactive なら --no-commit を受ける。"""
        p = sub.add_parser(name, parents=[common], help=help_text)
        if interactive:
            p.add_argument('--no-commit', action='store_true', help='変えたファイルをコミットしない')
        return p

    p = add('scan', 'ログを読み、スキル利用のエピソードと手がかりを数える')
    p.add_argument('--since', help='この日時より後を読む（既定は前回の実行。初回は first_run_lookback_days）')
    p.add_argument('--until', help='この日時までを読む（既定は今）')
    p.add_argument('--run', help='run ID（既定は自動で付ける）')
    p = add('sample', 'scan の結果からマスク済みの抜粋を作り、対象スキルの本文を写す')
    p.add_argument('--run', help='run ID（既定はいちばん新しい scan）')
    add('lint', 'Wiki の形を検査する')
    add('guard', '私的情報の検査に当たった変更を元に戻す')
    add('privacy', '追跡対象の全ファイルに私的情報の検査を掛ける')
    p = add('validate-proposal', '提案の形式と、置換の対象が今の本文に 1 か所だけあるかを検査する')
    p.add_argument('id')
    p.add_argument('--against', choices=('real', 'raw'), default='real', help='本物の置き場（既定）か raw の写しか')
    p.add_argument('--run', help='--against raw のときの run ID（既定はいちばん新しい写し）')
    p = add('apply', '提案を採用してスキルに当てる', True)
    p.add_argument('id')
    p.add_argument('--reason', help='採用の理由')
    p = add('reject', '提案を見送る', True)
    p.add_argument('id')
    p.add_argument('--reason', required=True, help='見送る理由')
    p = add('rollback', '適用済みの提案を取り消し、スナップショットからスキルを戻す', True)
    p.add_argument('id')
    p.add_argument('--force', action='store_true', help='適用後にスキルが書き換えられていても戻す')
    p.add_argument('--reason', help='取り消す理由')
    p = add('review-due', '見直し期限（review_at）を過ぎた適用済みの提案を並べる')
    p.add_argument('--all', action='store_true', help='期限の前のものも並べる')
    p = add('record-review', '見直しの結果を台帳に追記する', True)
    p.add_argument('id')
    p.add_argument('--verdict', required=True, choices=('keep', 'revise', 'revert'))
    p.add_argument('--note', help='見直しのメモ')
    p.add_argument('--force', action='store_true', help='revert のとき、適用後の書き換えごと戻す')
    p = add('feedback', '事故報告・満足度を inbox に追記する', True)
    p.add_argument('--host', required=True)
    p.add_argument('--skill', required=True)
    p.add_argument('--scope')
    p.add_argument('--verdict', required=True, choices=('good', 'bad'))
    p.add_argument('--note', required=True)
    p.add_argument('--session')
    p = add('answer', '質問に回答する', True)
    p.add_argument('id')
    p.add_argument('--text', required=True)
    p.add_argument('--revise', action='store_true', help='回答済みの質問の回答を置き換える')
    p = add('archive', 'パターンを archive へ移す', True)
    p.add_argument('id')
    p = add('commit-state', '「どこまで読んだか」を進める（週次バッチが取り込みのあとに呼ぶ）')
    p.add_argument('--run', required=True)
    add('status', '未決の提案・未回答の質問・見直し期限・未処理の事故報告・前回の実行を出す')
    add('skills-hash', 'スキルの置き場の全ファイルのハッシュの一覧を出す')
    return parser


def _emit(data: dict[str, Any], pretty: bool) -> None:
    """結果を JSON で stdout に出す（CLI の結果表示）。"""
    print(json.dumps(data, ensure_ascii=False, indent=2 if pretty else None))


def main(argv: list[str] | None = None) -> int:
    """CLI を実行し、終了コードを返す。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = build_parser()
    args = parser.parse_args(argv)
    pretty = bool(getattr(args, 'pretty', False))
    if not args.command:
        parser.print_usage(sys.stderr)
        return EXIT_USAGE
    started = time.monotonic()
    handler: logging.Handler | None = None
    code = EXIT_OK
    try:
        if is_unattended():
            try:
                _refuse_unattended(args)
            except UsageError:
                # 断ったことは、道具の置かれたリポジトリ（作業ツリー）のログに残す
                handler = _open_log(Path(__file__).resolve().parents[2], DEFAULT_LOG_RETENTION_DAYS)
                raise
        run_id = getattr(args, 'run', None)
        if run_id is not None:
            scan.check_run_id(run_id)
        ctx = _Context(args)
        retention = DEFAULT_LOG_RETENTION_DAYS
        try:
            # 設定の検査は、どのサブコマンドでも起動時に行う
            retention = ctx.cfg.log_retention_days
        finally:
            # 設定が読めなくても、失敗したことはログに残す
            handler = _open_log(ctx.repo, retention)
        _emit(COMMANDS[args.command](ctx), pretty)
    except CheckFailed as exc:
        code = EXIT_FAILED
        _emit(exc.payload or {'ok': False, 'message': str(exc)}, pretty)
    except UsageError as exc:
        code = EXIT_USAGE
        _emit({'ok': False, 'error': str(exc), **exc.payload}, pretty)
    except Exception as exc:  # noqa: BLE001 — CLI の最後の受け皿。想定外の例外も JSON と終了コードで返す
        code = EXIT_FAILED
        LOGGER.error('unexpected error', extra={'fields': {'command': args.command, 'error': type(exc).__name__}})
        _emit({'ok': False, 'error': '想定外のエラーで止まりました（%s: %s）' % (type(exc).__name__, str(exc)[:300])}, pretty)
    finally:
        level = logging.INFO if code == EXIT_OK else logging.WARNING
        LOGGER.log(level, 'command finished', extra={'fields': {
            'command': args.command, 'exit_code': code, 'duration_ms': int((time.monotonic() - started) * 1000)}})
        if handler is not None:
            LOGGER.removeHandler(handler)
            handler.close()
    return code
