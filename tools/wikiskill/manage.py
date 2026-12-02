# tools/wikiskill/manage.py
"""利用者とのやりとりの道具（feedback / answer / archive / status）。"""
from __future__ import annotations

import datetime
import re
from pathlib import Path
from typing import Any

from . import wiki
from .config import Config
from .ops import ensure_clean, one_line, review_due
from .scan import forget_read_answer, load_state, read_answer_ids
from .skills import SkillResolver
from .util import (CheckFailed, UsageError, git, git_commit_paths, is_git_repo, parse_frontmatter, read_text,
                   write_text)

CORRECTIONS = Path('inbox') / 'corrections.md'
QUESTIONS = Path('inbox') / 'questions.md'
INDEX = Path('wiki') / 'index.md'
LOG = Path('wiki') / 'log.md'


def _append_line(path: Path, line: str) -> None:
    """ファイルの末尾に 1 行足す。"""
    text = read_text(path) if path.is_file() else ''
    write_text(path, (text.rstrip('\n') + '\n' if text.strip() else text) + line + '\n')


def feedback(repo: Path, cfg: Config, host: str, skill: str, verdict: str, note: str, today: datetime.date,
             scope: str | None = None, session: str | None = None, commit: bool = True) -> dict[str, Any]:
    """事故報告・満足度を inbox/corrections.md に 1 項追記する。"""
    if host not in cfg.hosts:
        raise UsageError("host '%s' は設定にありません（使えるのは %s）" % (host, ' / '.join(cfg.hosts)))
    if verdict not in ('good', 'bad'):
        raise UsageError('--verdict は good か bad です')
    if not note.strip():
        raise UsageError('--note に何が起きたかを書いてください')
    privacy = ensure_clean(cfg, note, session or '')
    hits = SkillResolver(cfg).find(skill, scope)
    if len(hits) > 1:
        raise UsageError('同じ名前のスキルが複数の置き場にあります。--scope で選んでください',
                         {'candidates': [{'scope': t.scope, 'target': t.display, 'path': t.path} for t in hits]})
    if hits:
        target = hits[0].display
    elif scope:
        target = '%s:%s' % (scope, skill)  # 置き場に今は無いスキル（プラグインなど）も、scope を明示すれば受ける
    else:
        raise UsageError("スキル '%s' が置き場に見つかりません。--scope で置き場を指定してください" % skill)
    # スキルや置き場の名前そのものが私的情報の検査に当たるときは、伏せた形で書く（inbox は git 管理）
    shown = privacy.mask(target)
    name_hidden = shown != target
    target = shown
    line = '- [ ] %s | %s | %s | %s | %s | session=%s' % (
        today.isoformat(), host, target, verdict, one_line(note), re.sub(r'\s+', '', session or '') or '-')
    _append_line(repo / CORRECTIONS, line)
    committed = git_commit_paths(repo, [repo / CORRECTIONS], 'chore(wikiskill): feedback %s (%s)' % (target, verdict), commit)
    return {'ok': True, 'target': target, 'name_hidden': name_hidden, 'host': host, 'verdict': verdict,
            'commit': committed}


def answer(repo: Path, raw: Path, cfg: Config, question_id: str, text: str, today: datetime.date,
           revise: bool = False, commit: bool = True) -> dict[str, Any]:
    """質問に回答を書き、回答済みにする。回答は次の週の保守役が証拠として読む。

    revise=True のときは、回答済みの質問の回答を置き換える（保守役がもう読んでいても、次の週次でもう一度読む）。
    """
    if not text.strip():
        raise UsageError('--text に回答を書いてください')
    ensure_clean(cfg, text)
    path = repo / QUESTIONS
    lines = read_text(path).split('\n') if path.is_file() else []
    for index, line in enumerate(lines):
        match = wiki.QUESTION_RE.match(line)
        if not match or match.group(2) != question_id:
            continue
        answered = match.group(1) == 'x'
        if answered and not revise:
            raise CheckFailed('answer', {'ok': False, 'id': question_id, 'message':
                              'この質問は回答済みです（回答を置き換えるときは --revise を付けてください）'})
        if revise and not answered:
            raise CheckFailed('answer', {'ok': False, 'id': question_id, 'message':
                              'この質問にはまだ回答がありません（--revise は回答済みの質問に使います）'})
        if answered:
            # いまの回答の行（質問の直後に続く「  - 回答 ...」）を外す
            while index + 1 < len(lines) and wiki.ANSWER_RE.match(lines[index + 1]):
                del lines[index + 1]
        lines[index] = line.replace('- [ ]', '- [x]', 1)
        lines.insert(index + 1, '  - 回答 %s: %s' % (today.isoformat(), one_line(text)))
        write_text(path, '\n'.join(lines))
        if answered:
            forget_read_answer(raw, question_id)
        message = 'chore(wikiskill): answer %s%s' % (question_id, ' (revise)' if answered else '')
        committed = git_commit_paths(repo, [path], message, commit)
        return {'ok': True, 'id': question_id, 'revised': answered, 'commit': committed}
    raise UsageError('質問がありません: %s' % question_id)


def archive(repo: Path, pattern_id: str, today: datetime.date, commit: bool = True) -> dict[str, Any]:
    """パターンを wiki/archive/ へ移し、index から外し、log に 1 行足す。"""
    if not wiki.PATTERN_ID_RE.match(pattern_id):
        raise UsageError('パターン ID は P-0001 の形です')
    matches = sorted((repo / 'wiki' / 'patterns').glob(pattern_id + '-*.md'))
    if not matches:
        raise UsageError('パターンがありません: %s' % pattern_id)
    source = matches[0]
    dest = repo / 'wiki' / 'archive' / source.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    meta, _, _ = parse_frontmatter(read_text(source))
    changed: list[Path | str] = [source, dest, repo / INDEX, repo / LOG]
    moved = is_git_repo(repo) and git(repo, 'mv', '--', source.relative_to(repo).as_posix(),
                                      dest.relative_to(repo).as_posix())[0] == 0
    if not moved:
        source.rename(dest)
    # 移したページの中の、隣のパターンへのリンクを直す
    text = read_text(dest)
    fixed = re.sub(r'\]\((P-\d{4}-[a-z0-9-]+\.md)\)', r'](../patterns/\1)', text)
    if fixed != text:
        write_text(dest, fixed)
    # ほかのページからこのパターンへのリンクを直す
    for other in sorted((repo / 'wiki').rglob('*.md')):
        if other == dest or other == repo / INDEX:
            continue
        before = read_text(other)
        prefix = '' if other.parent == repo / 'wiki' else '../'
        after = before.replace('](%s)' % source.name, '](../archive/%s)' % source.name)
        after = after.replace('](patterns/%s)' % source.name, '](%sarchive/%s)' % (prefix, source.name))
        if other.parent == dest.parent:
            after = after.replace('](../patterns/%s)' % source.name, '](%s)' % source.name)
        if after != before:
            write_text(other, after)
            changed.append(other)
    index_path = repo / INDEX
    if index_path.is_file():
        kept = [line for line in read_text(index_path).split('\n')
                if not ((m := wiki.INDEX_RE.match(line)) and m.group(1) == pattern_id)]
        write_text(index_path, '\n'.join(kept))
    log_path = repo / LOG
    log_text = read_text(log_path) if log_path.is_file() else '# 週次の記録\n'
    write_text(log_path, log_text.rstrip('\n') + '\n\n## [%s] archive | %s\n- %s %s を archive へ移した\n' % (
        today.isoformat(), pattern_id, pattern_id, one_line(str((meta or {}).get('name', '')))))
    committed = git_commit_paths(repo, changed, 'chore(wikiskill): archive %s' % pattern_id, commit)
    return {'ok': True, 'id': pattern_id, 'moved_to': dest.relative_to(repo).as_posix(), 'commit': committed}


def _report_order(path: Path, meta: dict[str, Any]) -> tuple[str, str, int]:
    """レポートを新しい順に並べるためのキー（日付、時刻、時刻付きの別名か）。

    同じ日に 2 件あるとき、名前の並びでは「-weekly-153000.md」が「-weekly.md」より前に来てしまうので、
    frontmatter の run_id（YYYYMMDD-HHMMSS）の時刻と、ファイル名の時刻（その日の 2 件目に付く）の遅いほうで比べる。
    """
    run = re.match(r'^\d{8}-(\d{6})', str(meta.get('run_id') or ''))
    named = re.search(r'-weekly-(\d{6})$', path.stem)
    stamp = max(run.group(1) if run else '000000', named.group(1) if named else '000000')
    return path.name[:10], stamp, 1 if named else 0


def _last_run(repo: Path) -> dict[str, Any] | None:
    """いちばん新しいレポートの frontmatter から、前回の実行（日付・エンジン・結果）を取る。"""
    base = repo / 'reports'
    found: list[tuple[tuple[str, str, int], Path, dict[str, Any]]] = []
    for path in sorted(base.glob('*.md')) if base.is_dir() else []:
        meta, _, _ = parse_frontmatter(read_text(path))
        found.append((_report_order(path, meta or {}), path, meta or {}))
    if not found:
        return None
    _, latest, meta = max(found, key=lambda item: item[0])
    return {'report': latest.relative_to(repo).as_posix(), 'date': latest.name[:10],
            'engine': meta.get('engine'), 'status': meta.get('status'), 'run_id': meta.get('run_id')}


def status(repo: Path, raw: Path, cfg: Config, today: datetime.date) -> dict[str, Any]:
    """未決の提案、未回答の質問、見直し期限の来た変更、未処理の事故報告、前回の実行。"""
    proposals = wiki.load_proposals(repo)
    pending = [{'id': p.id, 'target': p.meta.get('target'), 'action': p.meta.get('action'),
                'hosts': p.meta.get('hosts'), 'patterns': p.meta.get('patterns'), 'created': p.meta.get('created')}
               for p in proposals if p.meta.get('status') == 'pending']
    questions = wiki.load_questions(repo)
    scanned_until = str(load_state(raw).get('scanned_until') or '')
    # 回答済みで、「保守役が読んだ」の記録（取り込みのときに commit-state が付ける）に無いものが、新しい回答
    read_ids = read_answer_ids(raw)
    answered_new = [q for q in questions if q.answered and q.id not in read_ids]
    corrections = [c for c in wiki.load_corrections(repo) if not c['done']]
    patterns = wiki.load_patterns(repo, include_archive=True)
    limit = (today - datetime.timedelta(days=int(cfg.get('archive_after_days')))).isoformat()
    candidates = [p.id for p in patterns if not p.archived and p.meta.get('status') == 'resolved'
                  and str(p.meta.get('last_seen', '9999')) <= limit]
    due = review_due(repo, today)
    return {
        'ok': True,
        'counts': {'proposals_pending': len(pending), 'questions_open': sum(1 for q in questions if not q.answered),
                   'questions_answered_new': len(answered_new), 'reviews_due': len(due),
                   'corrections_open': len(corrections), 'archive_candidates': len(candidates),
                   'patterns': sum(1 for p in patterns if not p.archived)},
        'pending_proposals': pending,
        'open_questions': [{'id': q.id, 'date': q.date, 'question': q.text, 'basis': q.basis}
                           for q in questions if not q.answered],
        'answered_questions_new': [{'id': q.id, 'answered': q.answer_date} for q in answered_new],
        'reviews_due': due,
        'open_corrections': corrections,
        'archive_candidates': candidates,
        'last_run': _last_run(repo),
        'scanned_until': scanned_until or None,
        'next_pattern_id': wiki.next_id('P', [p.id for p in patterns]),
        'next_question_id': wiki.next_id('Q', [q.id for q in questions]),
    }
