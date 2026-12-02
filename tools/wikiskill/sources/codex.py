# tools/wikiskill/sources/codex.py
"""Codex CLI のログ（~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl）を読む部品。

スキル利用の専用レコードは無いので、SKILL.md を読んだ跡（どの置き場のものでも）で
エピソードの開始を見つける。指示文の言及だけのものは evidence: "mention"（弱い手がかり）。
利用者の入力は、版によって形が違う。0.137.0 までは event_msg の user_message（message）、
0.166.0 からは event_msg の item_completed で item.type が UserMessage（content[].text）。両方を読む。
`.jsonl.zst` は読まず、数だけ数える。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..skills import Target
from ..util import clip, ts_key
from .base import Episode, HostResult, Mask, ScanContext, make_episode

_SKILL_MD_RE = re.compile(r'([^\s"\'`|;<>()=,]*[\\/])SKILL\.md', re.IGNORECASE)
_HOME_PREFIXES = ('~', '$HOME', '$env:USERPROFILE', '${env:USERPROFILE}', '%USERPROFILE%', '${HOME}')
_LIMIT_WORDS = ('usage_limit', 'usagelimit', 'usage limit', 'rate_limit', 'rate limit', 'quota')

USER_TEXT_LIMIT = 2000
ASSISTANT_TEXT_LIMIT = 600
TOOL_INPUT_LIMIT = 300
TOOL_ERROR_LIMIT = 400
MIN_MENTION_NAME = 4


@dataclass
class _Event:
    """ログ 1 行から取り出した、数えるのに要る分だけの情報。"""

    number: int
    begin: int
    end: int
    key: str | None
    kind: str  # user / read / cmd / task / other
    text: str = ''
    reads: list[Target] = field(default_factory=list)
    failed: bool = False
    error: str = ''  # '' / limit / other


@dataclass
class _Session:
    session_id: str = ''
    cwd: str | None = None
    model: str = ''
    originator: str = ''
    events: list[_Event] = field(default_factory=list)


def _expand(raw: str, cwd: str | None) -> Path | None:
    """コマンドの中のパスを絶対パスにする。"""
    text = raw.replace('\\\\', '\\').strip()
    for prefix in _HOME_PREFIXES:
        if text.startswith(prefix) and text[len(prefix):len(prefix) + 1] in ('/', '\\', ''):
            return Path(str(Path.home()) + text[len(prefix):])
    path = Path(text)
    if path.is_absolute() or re.match(r'^[A-Za-z]:[\\/]', text):
        return path
    return Path(cwd) / path if cwd else None


def _reads_in(texts: list[str], cwd: str | None, ctx: ScanContext) -> list[Target]:
    """文字列の中から、置き場にあるスキルの SKILL.md を指すパスを探す。"""
    found: list[Target] = []
    for text in texts:
        if 'SKILL.md' not in text and 'skill.md' not in text.lower():
            continue
        for match in _SKILL_MD_RE.finditer(text):
            skill_dir = _expand(match.group(1), cwd)
            if skill_dir is None:
                continue
            target = ctx.resolver.resolve(skill_dir, known_only=True)
            if target is not None and target not in found:
                found.append(target)
    return found


def _command_text(item: dict[str, Any]) -> str:
    """CommandExecution のコマンドを 1 つの文字列にする。"""
    command = item.get('command')
    if isinstance(command, list):
        return ' '.join(str(c) for c in command)
    return str(command or '')


def _error_kind(error: Any) -> str:
    """task_complete.error の種類。使用上限なら limit、それ以外のエラーは other。"""
    if not error:
        return ''
    blob = json.dumps(error, ensure_ascii=False).lower() if not isinstance(error, str) else error.lower()
    return 'limit' if any(word in blob for word in _LIMIT_WORDS) else 'other'


def _user_text(rec: dict[str, Any]) -> str | None:
    """利用者の入力の行なら、その本文を返す（旧形式の user_message と、今の版の UserMessage の両方）。"""
    payload = rec.get('payload')
    if rec.get('type') != 'event_msg' or not isinstance(payload, dict):
        return None
    if payload.get('type') == 'user_message':
        return str(payload.get('message') or '')
    item = payload.get('item')
    if payload.get('type') == 'item_completed' and isinstance(item, dict) and item.get('type') == 'UserMessage':
        return _item_text(item)
    return None


class _UserDedupe:
    """同じ入力が旧形式と今の形式の両方で続けて出る版に備え、直前の入力と本文が同じものを 1 回に数える。"""

    def __init__(self) -> None:
        """まだ何も見ていない状態で始める。"""
        self._last: str | None = None

    def is_repeat(self, text: str) -> bool:
        """直前の入力（間にコマンドや完了をはさまないもの）と同じ本文なら True。"""
        same = self._last is not None and text.strip() == self._last
        self._last = text.strip()
        return same

    def reset(self) -> None:
        """入力のあとに別の出来事があった。次の入力は、同じ本文でも別の入力として数える。"""
        self._last = None


def _event_of(rec: dict[str, Any], number: int, begin: int, end: int, session: _Session,
              ctx: ScanContext) -> _Event | None:
    """ログ 1 行を _Event にする。数えるものが無い行は None。"""
    payload = rec.get('payload')
    if not isinstance(payload, dict):
        return None
    rtype, ptype = rec.get('type'), payload.get('type')
    key = ts_key(rec.get('timestamp'))
    if rtype == 'session_meta':
        session.session_id = str(payload.get('id') or payload.get('session_id') or '')
        session.cwd = payload.get('cwd') or session.cwd
        session.originator = str(payload.get('originator') or '')
        return None
    if rtype == 'turn_context':
        session.cwd = session.cwd or payload.get('cwd')
        session.model = str(payload.get('model') or session.model)
        return None
    user_text = _user_text(rec)
    if user_text is not None:
        return _Event(number, begin, end, key, 'user', text=user_text)
    if rtype == 'event_msg' and ptype == 'task_complete':
        return _Event(number, begin, end, key, 'task', error=_error_kind(payload.get('error')))
    item = payload.get('item')
    if rtype == 'event_msg' and ptype == 'item_completed' and isinstance(item, dict):
        if item.get('type') != 'CommandExecution':
            return _Event(number, begin, end, key, 'other')
        cwd = item.get('cwd') or session.cwd
        texts = [_command_text(item)]
        for parsed in item.get('parsed_cmd') or []:
            if isinstance(parsed, dict) and isinstance(parsed.get('path'), str):
                texts.append(parsed['path'])
        exit_code = item.get('exit_code')
        failed = item.get('status') == 'failed' or (isinstance(exit_code, int) and exit_code != 0)
        return _Event(number, begin, end, key, 'cmd', reads=_reads_in(texts, cwd, ctx), failed=failed)
    if rtype == 'response_item' and ptype in ('custom_tool_call', 'function_call', 'local_shell_call'):
        texts = [str(payload.get(name)) for name in ('input', 'arguments', 'action') if payload.get(name)]
        return _Event(number, begin, end, key, 'read', reads=_reads_in(texts, session.cwd, ctx))
    return None


def _load(path: Path, ctx: ScanContext) -> _Session:
    """ファイル 1 つを読み、_Session にする。"""
    session = _Session()
    dedupe = _UserDedupe()
    offset = 0
    with open(path, 'rb') as fh:
        for number, line in enumerate(fh, 1):
            begin, offset = offset, offset + len(line)
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            event = _event_of(rec, number, begin, offset, session, ctx)
            if event is None:
                continue
            if event.kind == 'user':
                if dedupe.is_repeat(event.text):
                    continue
            elif event.kind in ('cmd', 'task'):
                dedupe.reset()
            session.events.append(event)
    if not session.session_id:
        session.session_id = path.stem.replace('rollout-', '')
    return session


def _count(episode: Episode, event: _Event, ctx: ScanContext) -> None:
    """イベント 1 つ分の手がかりを数える。"""
    if event.kind == 'cmd' and event.failed:
        episode.signals['command_failed'] += 1
    elif event.kind == 'task':
        if event.error == 'limit':
            episode.signals['usage_limit'] += 1
        elif event.error:
            episode.signals['tool_errors'] += 1
        episode.ended_normally = not event.error
    elif event.kind == 'user' and event.text.strip():
        episode.user_inputs += 1
        episode.ended_normally = False
        if ctx.is_correction(event.text):
            episode.signals['correction_phrases'] += 1


def _mention_patterns(ctx: ScanContext) -> list[tuple[str, re.Pattern[str]]]:
    """今あるスキルの名前を、パスの一部としてではなく語として探す正規表現。"""
    names = sorted({t.name.rsplit('/', 1)[-1] for t in ctx.resolver.installed()})
    return [(name, re.compile(r'(?<![\w./\\-])' + re.escape(name) + r'(?![\w/\\-])'))
            for name in names if len(name) >= MIN_MENTION_NAME]


def _episodes_of(path: Path, session: _Session, ctx: ScanContext,
                 mention_patterns: list[tuple[str, re.Pattern[str]]]) -> list[Episode]:
    """_Session からエピソードを取り出す。"""
    sid = session.session_id
    id_head = sid[:8] + (sid[-4:] if len(sid) > 12 else '')

    def new_episode(target: Target, event: _Event, evidence: str) -> Episode:
        """このセッションの情報を埋めた Episode を作る。"""
        return make_episode(
            ctx, target, episode_id='%s-L%d' % (id_head, event.number), cwd=session.cwd, session=sid,
            source_file=path, line=event.number, byte=event.begin, started_at=(event.key or '') + 'Z',
            entrypoint=session.originator, model=session.model, evidence=evidence)

    episodes: list[Episode] = []
    current: Episode | None = None
    records = 0
    user_count = 0
    read_at: dict[str, int] = {}  # スキルごとに、最後に読んだ時点の利用者の入力の数
    for event in session.events:
        if event.kind == 'user':
            user_count += 1
        started = False
        for target in event.reads:
            previous = read_at.get(target.path)
            read_at[target.path] = user_count
            if current is not None and current.skill_path == target.path:
                # 利用者の入力をはさんで同じスキルを読み直したときだけ、呼び直しとして数える
                if previous is not None and user_count > previous:
                    current.signals['reinvoked'] += 1
                continue
            if previous is not None and user_count > previous:
                for earlier in episodes:
                    if earlier.skill_path == target.path:
                        # 別のスキルをはさんだ読み直しは、弱い手がかりにとどめる
                        earlier.signals['reinvoked_later'] += 1
                        break
            current = None
            if not ctx.in_window(event.key):
                continue
            current = new_episode(target, event, 'skill_read')
            current.byte_range[1] = event.end
            episodes.append(current)
            records, started = 1, True
            current.records = 1
        if started or current is None or current.truncated:
            continue
        if event.key is not None and event.key > ctx.until_key:
            break
        _count(current, event, ctx)
        current.line_range[1], current.byte_range[1] = event.number, event.end
        records += 1
        current.records = records
        if records >= ctx.max_records:
            current.truncated = True
    episodes.extend(_mention_episodes(session, ctx, mention_patterns, set(read_at), new_episode))
    for episode in episodes:
        episode.suspect = ctx.classify(episode)
    return episodes


def _mention_episodes(session: _Session, ctx: ScanContext, patterns: list[tuple[str, re.Pattern[str]]],
                      read_paths: set[str], new_episode: Any) -> list[Episode]:
    """SKILL.md を読んだ跡が無く、指示文で名前が出ただけのスキルを、弱い手がかりとして拾う。"""
    found: list[Episode] = []
    seen: set[str] = set(read_paths)
    for index, event in enumerate(session.events):
        if event.kind != 'user' or not ctx.in_window(event.key):
            continue
        for name, pattern in patterns:
            if not pattern.search(event.text):
                continue
            target = ctx.resolver.preferred_for_host(name, ctx.host.root, session.cwd)
            if target is None or target.path in seen:
                continue
            seen.add(target.path)
            episode = new_episode(target, event, 'mention')
            episode.records = 1
            episode.episode_id += '-m%d' % (len(found) + 1)
            rest = session.events[index + 1:index + ctx.max_records]
            for later in rest:
                if later.key is not None and later.key > ctx.until_key:
                    break
                _count(episode, later, ctx)
                episode.line_range[1], episode.byte_range[1] = later.number, later.end
                episode.records += 1
            episode.byte_range[1] = max(episode.byte_range[1], event.end)
            episode.truncated = len(session.events) - index - 1 > len(rest)
            found.append(episode)
    return found


def scan(ctx: ScanContext) -> HostResult:
    """期間内に更新されたログを読み、エピソードの列を返す。"""
    result = HostResult()
    zst_total = 0
    for path in ctx.host.root.rglob('*.jsonl.zst'):
        zst_total += 1
        try:
            if path.stat().st_mtime >= ctx.since_epoch:
                result.skipped_zst += 1
        except OSError:
            continue
    result.extra['zst_total'] = zst_total
    patterns = _mention_patterns(ctx)
    for path in sorted(ctx.host.root.rglob('*.jsonl')):
        try:
            if path.stat().st_mtime < ctx.since_epoch:
                continue
            result.files += 1
            session = _load(path, ctx)
        except OSError:
            result.unreadable_files += 1
            continue
        if ctx.excluded_cwd(session.cwd):
            continue
        result.sessions += 1
        result.episodes.extend(_episodes_of(path, session, ctx, patterns))
    return result


# ---------------------------------------------------------------- 抜粋

def _item_text(item: dict[str, Any]) -> str:
    """item の content の文字列。"""
    content = item.get('content')
    if isinstance(content, list):
        return ''.join(str(c.get('text', '')) for c in content if isinstance(c, dict))
    return ''


def _render_record(rec: dict[str, Any], mask: Mask, dedupe: _UserDedupe) -> list[str]:
    """レコード 1 つを抜粋の行にする（成功したコマンドの出力は入れない）。文は伏せてから切る。"""
    payload = rec.get('payload')
    if not isinstance(payload, dict) or rec.get('type') != 'event_msg':
        return []
    stamp = (ts_key(rec.get('timestamp')) or '')[11:19]
    ptype = payload.get('type')
    out: list[str] = []
    user_text = _user_text(rec)
    if user_text is not None:
        if not dedupe.is_repeat(user_text):
            out.append('USER: ' + clip(mask(user_text.strip()), USER_TEXT_LIMIT))
    elif ptype == 'task_complete':
        dedupe.reset()
        if payload.get('error'):
            error = payload['error']
            info = error.get('codex_error_info') if isinstance(error, dict) else ''
            out.append('TASK_ERROR: %s' % clip(mask(str(info or 'error')), 100))
    elif ptype == 'item_completed' and isinstance(payload.get('item'), dict):
        item = payload['item']
        kind = item.get('type')
        if kind == 'AgentMessage' and _item_text(item).strip():
            out.append('ASSISTANT: ' + clip(mask(_item_text(item).strip()), ASSISTANT_TEXT_LIMIT))
        elif kind == 'CommandExecution':
            dedupe.reset()
            command = mask(' '.join(_command_text(item).split()))
            if _SKILL_MD_RE.search(command):
                # 読んだ中身（スキルの本文）は入れない
                out.append('SKILL.md を読んだ: ' + clip(command, TOOL_INPUT_LIMIT))
            else:
                out.append('TOOL shell: ' + clip(command, TOOL_INPUT_LIMIT))
            exit_code = item.get('exit_code')
            if item.get('status') == 'failed' or (isinstance(exit_code, int) and exit_code != 0):
                output = mask(str(item.get('aggregated_output') or '').strip())
                out.append('TOOL_ERROR(exit %s): %s' % (exit_code, clip(output, TOOL_ERROR_LIMIT)))
        elif kind == 'FileChange' and isinstance(item.get('changes'), dict):
            out.append('TOOL apply_patch: ' + clip(mask(', '.join(item['changes'].keys())), TOOL_INPUT_LIMIT))
    return ['[%s] %s' % (stamp, line) for line in out]


def render(episode: dict[str, Any], max_records: int, mask: Mask) -> str:
    """エピソードの範囲を読み直して、抜粋の本文を作る。文はレコードごとに伏せてから切る。"""
    begin, end = episode['byte_range']
    lines = [mask('SKILL: %s（本文は省略。置き場: %s。evidence=%s）' % (
        episode['target'], episode['skill_path'], episode.get('evidence', '')))]
    dedupe = _UserDedupe()
    offset = begin
    count = 0
    with open(episode['source_file'], 'rb') as fh:
        fh.seek(begin)
        for line in fh:
            offset += len(line)
            try:
                rec = json.loads(line)
            except ValueError:
                rec = None
            if isinstance(rec, dict):
                rendered = _render_record(rec, mask, dedupe)
                if rendered:
                    lines.extend(rendered)
                    count += 1
            if offset >= end or count >= max_records:
                break
    return '\n'.join(lines)
