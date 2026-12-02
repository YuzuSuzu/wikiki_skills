# tools/wikiskill/lint.py
"""Wiki の形の検査（設計書 7 章の書式、index の載せ漏れ・余り、切れたリンク、提案・inbox・レポート）。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import wiki
from .config import Config
from .util import CheckFailed, parse_date, parse_frontmatter, read_text

BODY_MIN_LINES = 10
BODY_MAX_LINES = 30
LOG_MIN_LINES = 3
LOG_MAX_LINES = 6
REPORT_STATUSES = ('ok', 'failed', 'empty')
REQUIRED_FILES = ('wiki/index.md', 'wiki/log.md', 'wiki/skill-impact.md',
                  'inbox/corrections.md', 'inbox/questions.md')


class _Errors:
    """検査で見つけた違反を貯める。"""

    def __init__(self, repo: Path) -> None:
        """違反の入れ物を作る。"""
        self.repo = repo
        self.items: list[dict[str, Any]] = []

    def add(self, path: Path, code: str, message: str, line: int = 0) -> None:
        """違反を 1 件足す。"""
        item: dict[str, Any] = {'file': path.relative_to(self.repo).as_posix(), 'code': code, 'message': message}
        if line:
            item['line'] = line
        self.items.append(item)


def _check_dates(errors: _Errors, path: Path, meta: dict[str, Any], keys: tuple[str, ...]) -> None:
    """日付の項が YYYY-MM-DD かを確かめる。"""
    for key in keys:
        if key in meta and parse_date(meta[key]) is None:
            errors.add(path, 'bad-date', '%s は YYYY-MM-DD で書いてください' % key)


def _check_pattern(errors: _Errors, pattern: wiki.Pattern, hosts: set[str]) -> None:
    """パターン 1 ページの書式。"""
    path, meta = pattern.path, pattern.meta
    name_match = wiki.PATTERN_FILE_RE.match(path.name)
    if not name_match:
        errors.add(path, 'pattern-filename', 'ファイル名は P-0001-<英小文字・数字・ハイフン>.md の形にしてください')
    if not meta:
        errors.add(path, 'frontmatter-missing', 'frontmatter がありません')
        return
    for key in wiki.PATTERN_KEYS:
        if key not in meta or meta[key] == '':
            errors.add(path, 'frontmatter-key', 'frontmatter に %s がありません' % key)
    if name_match and meta.get('id') != name_match.group(1):
        errors.add(path, 'pattern-id', 'id がファイル名（%s）と合っていません' % name_match.group(1))
    if meta.get('kind') not in ('failure', 'success'):
        errors.add(path, 'pattern-kind', 'kind は failure か success です')
    if meta.get('status') not in ('active', 'resolved'):
        errors.add(path, 'pattern-status', 'status は active か resolved です')
    targets = meta.get('targets')
    if not isinstance(targets, list) or not targets or not all(
            isinstance(t, str) and wiki.TARGET_RE.match(t) for t in targets):
        errors.add(path, 'pattern-targets', 'targets は ["<scope>:<名前>", ...] の形で 1 つ以上書いてください')
    listed_hosts = meta.get('hosts')
    if (not isinstance(listed_hosts, list) or not listed_hosts
            or not all(isinstance(h, str) for h in listed_hosts)):
        errors.add(path, 'pattern-hosts', 'hosts は ["claude-code", ...] の形で 1 つ以上書いてください')
        listed_hosts = []
    for host in listed_hosts:
        if host not in hosts:
            errors.add(path, 'unknown-host', "hosts の '%s' は設定に無い host です" % host)
    _check_dates(errors, path, meta, ('first_seen', 'last_seen'))
    first, last = parse_date(meta.get('first_seen')), parse_date(meta.get('last_seen'))
    if first and last and first > last:
        errors.add(path, 'date-order', 'first_seen が last_seen より後です')

    titles = [title for title, _ in wiki.sections_of(pattern.body) if title]
    if tuple(titles) != wiki.PATTERN_SECTIONS:
        errors.add(path, 'pattern-sections', '節は「%s」の順に 4 つ書いてください' % '・'.join(wiki.PATTERN_SECTIONS))
    lines = [line for line in pattern.body.split('\n') if line.strip()]
    if not BODY_MIN_LINES <= len(lines) <= BODY_MAX_LINES:
        errors.add(path, 'pattern-length', '本文（空行を除く）は %d〜%d 行にしてください（今は %d 行）' % (
            BODY_MIN_LINES, BODY_MAX_LINES, len(lines)))
    _check_evidence(errors, pattern, hosts, set(listed_hosts))


def _check_evidence(errors: _Errors, pattern: wiki.Pattern, hosts: set[str], listed: set[str]) -> None:
    """証拠の節の行の形と、evidence_count・hosts との一致。"""
    path = pattern.path
    count = 0
    for title, lines in wiki.sections_of(pattern.body):
        if title != '証拠':
            continue
        for line in lines:
            if not line.startswith('- '):
                continue
            match = wiki.EVIDENCE_RE.match(line)
            if not match:
                errors.add(path, 'evidence-format',
                           '証拠の行は「- YYYY-MM-DD | <host> | <project> | <session 8 文字> | <1 行>」の形にしてください')
                continue
            count += 1
            host = match.group(2)
            if host not in hosts:
                errors.add(path, 'unknown-host', "証拠の host '%s' は設定に無い host です" % host)
            elif host not in listed:
                errors.add(path, 'evidence-host', "証拠の host '%s' が frontmatter の hosts にありません" % host)
            if len(match.group(4)) > 8:
                errors.add(path, 'evidence-session', 'session は先頭 8 文字までにしてください')
    if pattern.meta.get('evidence_count') != count:
        errors.add(path, 'evidence-count', 'evidence_count（%s）が証拠の行の数（%d）と合っていません' % (
            pattern.meta.get('evidence_count'), count))


def _check_index(errors: _Errors, repo: Path, patterns: list[wiki.Pattern]) -> None:
    """index の行の形、載せ漏れ・余り。"""
    path = repo / 'wiki' / 'index.md'
    if not path.is_file():
        return
    listed: dict[str, int] = {}
    for number, line in enumerate(read_text(path).split('\n'), 1):
        if not line.startswith('- '):
            continue
        match = wiki.INDEX_RE.match(line)
        if not match:
            errors.add(path, 'index-format',
                       '行は「- [P-0001 <名前>](patterns/P-0001-<slug>.md) — <説明> （host / host）」の形にしてください', number)
            continue
        if match.group(1) != match.group(4):
            errors.add(path, 'index-id', '表示の ID とリンク先の ID が合っていません', number)
        if not (path.parent / match.group(3)).is_file():
            errors.add(path, 'index-extra', 'リンク先のパターンがありません: %s' % match.group(3), number)
        if match.group(1) in listed:
            errors.add(path, 'index-duplicate', '%s が 2 回載っています' % match.group(1), number)
        listed[match.group(1)] = number
    for pattern in patterns:
        if not pattern.archived and pattern.id and pattern.id not in listed:
            errors.add(path, 'index-missing', '%s が index に載っていません' % pattern.id)


def _check_links(errors: _Errors, repo: Path) -> None:
    """wiki の中の相対リンクが切れていないか。"""
    base = repo / 'wiki'
    if not base.is_dir():
        return
    for path in sorted(base.rglob('*.md')):
        for number, line, fenced in wiki.iter_lines(read_text(path)):
            if fenced:
                continue
            for link in wiki.LINK_RE.findall(line):
                if '://' in link or link.startswith(('#', 'mailto:')):
                    continue
                if not (path.parent / link.split('#', 1)[0]).exists():
                    errors.add(path, 'broken-link', 'リンクが切れています: %s' % link, number)


def _check_log(errors: _Errors, repo: Path) -> None:
    """log.md の見出しの形と、weekly の項の行数。"""
    path = repo / 'wiki' / 'log.md'
    if not path.is_file():
        return
    current: tuple[int, str, int] | None = None  # (見出しの行番号, 種類, 行数)

    def close() -> None:
        """1 つの項を読み終えたときに、weekly の行数を確かめる。"""
        if current and current[1].startswith('weekly') and not LOG_MIN_LINES <= current[2] <= LOG_MAX_LINES:
            errors.add(path, 'log-length', 'weekly の項は %d〜%d 行にしてください（今は %d 行）' % (
                LOG_MIN_LINES, LOG_MAX_LINES, current[2]), current[0])

    for number, line, fenced in wiki.iter_lines(read_text(path)):
        if not fenced and line.startswith('## '):
            close()
            match = wiki.LOG_HEAD_RE.match(line)
            if not match:
                errors.add(path, 'log-heading',
                           '見出しは「## [YYYY-MM-DD] weekly | engine=<claude|codex>」の形にしてください', number)
                current = None
            else:
                current = (number, match.group(2), 0)
        elif current and line.strip():
            current = (current[0], current[1], current[2] + 1)
    close()


def _check_impact(errors: _Errors, repo: Path) -> None:
    """skill-impact.md の見出しの形。"""
    path = repo / 'wiki' / 'skill-impact.md'
    if not path.is_file():
        return
    for number, line, fenced in wiki.iter_lines(read_text(path)):
        if not fenced and line.startswith('## ') and not wiki.IMPACT_HEAD_RE.match(line):
            errors.add(path, 'impact-heading',
                       '見出しは「## <提案 ID> | YYYY-MM-DD | <applied|rejected|rolled-back|review>」の形です（道具だけが追記します）',
                       number)


def _check_change(errors: _Errors, proposal: wiki.Proposal) -> None:
    """提案の「変更内容」の形（置換の対象が今の本文にあるかは validate-proposal が見る）。"""
    path = proposal.path
    try:
        change = proposal.change()
    except ValueError as exc:
        errors.add(path, 'proposal-change', '変更内容が読めません: %s' % exc)
        return
    action = proposal.meta.get('action')
    if action == 'patch':
        edits = change.get('edits')
        if not isinstance(edits, list) or not edits:
            errors.add(path, 'proposal-change', 'patch は {"edits": [...]} を 1 つ以上持つ必要があります')
            return
        for edit in edits:
            if (not isinstance(edit, dict) or edit.get('op') not in wiki.EDIT_OPS
                    or not isinstance(edit.get('file'), str) or not isinstance(edit.get('content'), str)):
                errors.add(path, 'proposal-edit', 'edit は file・op（append / replace / insert_after）・content を持つ必要があります')
            elif edit['op'] != 'append' and not (isinstance(edit.get('target'), str) and edit['target']):
                errors.add(path, 'proposal-edit', '%s には target が必要です' % edit['op'])
    elif action == 'create':
        files = change.get('files')
        if not isinstance(files, dict) or 'SKILL.md' not in files or not all(
                isinstance(v, str) for v in files.values()):
            errors.add(path, 'proposal-change', 'create は {"files": {"SKILL.md": "...", ...}} の形です')


def _check_proposals(errors: _Errors, repo: Path, hosts: set[str], pattern_ids: set[str]) -> None:
    """提案の frontmatter と節の形。"""
    for proposal in wiki.load_proposals(repo):
        path, meta = proposal.path, proposal.meta
        if not meta:
            errors.add(path, 'frontmatter-missing', 'frontmatter がありません')
            continue
        for key in wiki.PROPOSAL_KEYS:
            if key not in meta or meta[key] == '':
                errors.add(path, 'frontmatter-key', 'frontmatter に %s がありません' % key)
        if meta.get('id') != proposal.id:
            errors.add(path, 'proposal-id', 'id がファイル名と合っていません')
        if parse_date(proposal.id[:10]) is None:
            errors.add(path, 'proposal-filename', 'ファイル名は <YYYY-MM-DD>-<scope>-<skill>[-n].md の形にしてください')
        if meta.get('status') not in wiki.PROPOSAL_STATUSES:
            errors.add(path, 'proposal-status', 'status は %s のどれかです' % ' / '.join(wiki.PROPOSAL_STATUSES))
        if meta.get('action') not in ('create', 'patch'):
            errors.add(path, 'proposal-action', 'action は create か patch です')
        if meta.get('engine') not in ('claude', 'codex'):
            errors.add(path, 'proposal-engine', 'engine は claude か codex です')
        if not isinstance(meta.get('target'), str) or not wiki.TARGET_RE.match(meta.get('target', '')):
            errors.add(path, 'proposal-target', 'target は <scope>:<名前> の形にしてください')
        listed = meta.get('hosts')
        if (not isinstance(listed, list) or not listed
                or any(not isinstance(h, str) or h not in hosts for h in listed)):
            errors.add(path, 'proposal-hosts', 'hosts は設定にある host を 1 つ以上並べてください')
        refs = meta.get('patterns')
        if not isinstance(refs, list) or not refs:
            errors.add(path, 'proposal-patterns', 'patterns は根拠のパターンを 1 つ以上並べてください')
        else:
            for ref in refs:
                if not isinstance(ref, str) or ref not in pattern_ids:
                    errors.add(path, 'proposal-patterns', 'patterns の %s が wiki にありません' % (ref,))
        _check_dates(errors, path, meta, ('created',))
        titles = [title for title, _ in wiki.sections_of(proposal.body) if title]
        if tuple(titles) != wiki.PROPOSAL_SECTIONS:
            errors.add(path, 'proposal-sections', '節は「%s」の順に書いてください' % '・'.join(wiki.PROPOSAL_SECTIONS))
        else:
            _check_change(errors, proposal)


def _check_inbox(errors: _Errors, repo: Path, hosts: set[str]) -> None:
    """事故報告と質問の行の形。"""
    path = repo / 'inbox' / 'corrections.md'
    if path.is_file():
        for number, line in enumerate(read_text(path).split('\n'), 1):
            if not line.startswith('- ['):
                continue
            match = wiki.CORRECTION_RE.match(line)
            if not match:
                errors.add(path, 'correction-format',
                           '行は「- [ ] YYYY-MM-DD | <host> | <scope>:<名前> | good|bad | <メモ> | session=<任意>」の形にしてください', number)
            elif match.group(3) not in hosts:
                errors.add(path, 'unknown-host', "host '%s' は設定にありません" % match.group(3), number)
            elif not wiki.TARGET_RE.match(match.group(4)):
                errors.add(path, 'correction-target', '対象は <scope>:<名前> の形にしてください', number)
    path = repo / 'inbox' / 'questions.md'
    if not path.is_file():
        return
    lines = read_text(path).split('\n')
    seen: set[str] = set()
    for index, line in enumerate(lines):
        if not line.startswith('- ['):
            continue
        match = wiki.QUESTION_RE.match(line)
        if not match:
            errors.add(path, 'question-format',
                       '行は「- [ ] Q-0001 | YYYY-MM-DD | <質問> | 根拠: <episode-id>」の形にしてください', index + 1)
            continue
        if match.group(2) in seen:
            errors.add(path, 'question-duplicate', '%s が 2 回あります' % match.group(2), index + 1)
        seen.add(match.group(2))
        answered = index + 1 < len(lines) and wiki.ANSWER_RE.match(lines[index + 1]) is not None
        if match.group(1) == 'x' and not answered:
            errors.add(path, 'question-answer', '回答済み（[x]）の次の行に「  - 回答 YYYY-MM-DD: <文>」がありません', index + 1)
        if match.group(1) == ' ' and answered:
            errors.add(path, 'question-answer', '回答があるのに [ ] のままです', index + 1)


def _check_reports(errors: _Errors, repo: Path) -> None:
    """レポートの frontmatter（status・engine・run_id）。"""
    base = repo / 'reports'
    if not base.is_dir():
        return
    for path in sorted(base.glob('*.md')):
        meta, _, _ = parse_frontmatter(read_text(path))
        if not meta:
            errors.add(path, 'frontmatter-missing', 'frontmatter がありません')
            continue
        if meta.get('status') not in REPORT_STATUSES:
            errors.add(path, 'report-status', 'status は %s のどれかです' % ' / '.join(REPORT_STATUSES))
        for key in ('engine', 'run_id'):
            if key not in meta or meta[key] == '':
                errors.add(path, 'frontmatter-key', 'frontmatter に %s がありません' % key)


def run_lint(repo: Path, cfg: Config) -> dict[str, Any]:
    """Wiki の形を検査する。違反があれば CheckFailed（終了コード 1）。"""
    errors = _Errors(repo)
    hosts = set(cfg.hosts)
    for rel in REQUIRED_FILES:
        if not (repo / rel).is_file():
            errors.items.append({'file': rel, 'code': 'missing-file', 'message': 'ファイルがありません'})
    patterns = wiki.load_patterns(repo, include_archive=True)
    seen: dict[str, Path] = {}
    for pattern in patterns:
        _check_pattern(errors, pattern, hosts)
        if pattern.id in seen:
            errors.add(pattern.path, 'pattern-duplicate', '%s が %s と重複しています' % (pattern.id, seen[pattern.id].name))
        seen[pattern.id] = pattern.path
    _check_index(errors, repo, patterns)
    _check_links(errors, repo)
    _check_log(errors, repo)
    _check_impact(errors, repo)
    _check_proposals(errors, repo, hosts, set(seen))
    _check_inbox(errors, repo, hosts)
    _check_reports(errors, repo)
    result = {'ok': not errors.items, 'errors': errors.items,
              'counts': {'patterns': sum(1 for p in patterns if not p.archived),
                         'archived': sum(1 for p in patterns if p.archived),
                         'proposals': len(wiki.load_proposals(repo))}}
    if errors.items:
        raise CheckFailed('lint', result)
    return result
