# tools/wikiskill/sources/claude_code.py
"""Claude Code のログ（~/.claude/projects/<proj>/<session>.jsonl）を読む部品。

ログは巨大なので丸ごと読み込まない。1 行ずつ流し、バイト列で先に絞ってから JSON に解く。
数えるのは type が user / assistant の行だけ（api-request-blob などには同じ内容の写しがある）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

from ..util import clip, ts_key
from .base import Episode, HostResult, Mask, ScanContext, make_episode

BASE_PREFIX = 'Base directory for this skill:'
_BASE_BYTES = BASE_PREFIX.encode('utf-8')
_TYPE_NEEDLES = (b'"type":"user"', b'"type":"assistant"', b'"type": "user"', b'"type": "assistant"')
_INTERRUPT_PREFIX = '[Request interrupted by user'
_COMMAND_PREFIXES = ('<command-', '<local-command')

USER_TEXT_LIMIT = 2000
ASSISTANT_TEXT_LIMIT = 600
TOOL_INPUT_LIMIT = 300
TOOL_ERROR_LIMIT = 400
ARGUMENTS_LIMIT = 200


# ---------------------------------------------------------------- レコードの読み方

def _blocks(rec: dict[str, Any]) -> list[dict[str, Any]]:
    """message.content をブロックの配列として返す（文字列なら text 1 個にする）。"""
    message = rec.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}]
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def _text(rec: dict[str, Any]) -> str:
    """text のブロックをつなげた文字列。"""
    return ''.join(str(b.get('text', '')) for b in _blocks(rec) if b.get('type') == 'text')


def _skill_dir(rec: dict[str, Any]) -> str | None:
    """スキルの本文が流し込まれた行なら、スキルのフォルダを返す。"""
    if rec.get('type') != 'user' or rec.get('isMeta') is not True:
        return None
    text = _text(rec)
    if not text.startswith(BASE_PREFIX):
        return None
    first = text.split('\n', 1)[0][len(BASE_PREFIX):].strip()
    return first or None


def _is_human(rec: dict[str, Any]) -> bool:
    """利用者が打った入力か。"""
    origin = rec.get('origin')
    return rec.get('promptSource') == 'typed' or (isinstance(origin, dict) and origin.get('kind') == 'human')


def _is_interrupt(rec: dict[str, Any], text: str) -> bool:
    """利用者の割り込みの行か。"""
    return 'interruptedMessageId' in rec or text.lstrip().startswith(_INTERRUPT_PREFIX)


def _result_text(block: dict[str, Any]) -> str:
    """tool_result の中身の文字列。"""
    content = block.get('content')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ''.join(str(c.get('text', '')) for c in content if isinstance(c, dict))
    return ''


def _iter_records(fh: Any, start_line: int = 0) -> Iterator[tuple[int, int, int, bytes]]:
    """(行番号, 行の開始位置, 行の終了位置, 行) を順に返す。"""
    offset = fh.tell()
    number = start_line
    for line in fh:
        number += 1
        begin = offset
        offset += len(line)
        yield number, begin, offset, line


def _parse(line: bytes) -> dict[str, Any] | None:
    """user / assistant の行だけを JSON に解く。それ以外は None。"""
    if not any(n in line for n in _TYPE_NEEDLES):
        return None
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if not isinstance(rec, dict) or rec.get('type') not in ('user', 'assistant'):
        return None
    return rec


# ---------------------------------------------------------------- scan

def _count(episode: Episode, rec: dict[str, Any], ctx: ScanContext) -> None:
    """レコード 1 つ分の手がかりを数える。"""
    signals = episode.signals
    if rec['type'] == 'assistant':
        message = rec.get('message')
        episode.ended_normally = isinstance(message, dict) and message.get('stop_reason') == 'end_turn'
        return
    denial = rec.get('toolDenialKind')
    if denial == 'user-rejected':
        signals['user_rejected'] += 1
    elif denial == 'permission-rule':
        signals['rule_denied'] += 1
    else:
        for block in _blocks(rec):
            # hook_blocking_error はプラグインのフック由来の雑音。失敗に数えない
            if (block.get('type') == 'tool_result' and block.get('is_error') is True
                    and 'hook_blocking_error' not in _result_text(block)):
                signals['tool_errors'] += 1
    text = _text(rec)
    if _is_interrupt(rec, text):
        signals['interrupts'] += 1
        return
    if _is_human(rec) and rec.get('isMeta') is not True and text.strip():
        episode.user_inputs += 1
        episode.ended_normally = False
        if not text.lstrip().startswith(_COMMAND_PREFIXES) and ctx.is_correction(text):
            signals['correction_phrases'] += 1


def _session_of(path: Path, root: Path) -> tuple[str, bool, str]:
    """(セッション ID, サブエージェントか, エージェント ID) をパスから決める。"""
    parts = path.relative_to(root).parts
    if 'subagents' in parts:
        index = parts.index('subagents')
        session = parts[index - 1] if index >= 1 else path.stem
        agent = path.stem[len('agent-'):] if path.stem.startswith('agent-') else path.stem
        return session, True, agent
    return path.stem, False, ''


def _scan_file(path: Path, ctx: ScanContext) -> list[Episode]:
    """ファイル 1 つからエピソードを取り出す。"""
    session, is_sub, agent = _session_of(path, ctx.host.root)
    episodes: list[Episode] = []
    last_by_skill: dict[str, Episode] = {}
    current: Episode | None = None
    records = 0
    with open(path, 'rb') as fh:
        for number, begin, end, line in _iter_records(fh):
            has_base = _BASE_BYTES in line
            # エピソードの外では、スキルの読み込みの行だけを探す（ほとんどの行はここで捨てる）
            if not has_base and (current is None or current.truncated):
                continue
            rec = _parse(line)
            if rec is None:
                continue
            key = ts_key(rec.get('timestamp'))
            skill_dir = _skill_dir(rec) if has_base else None
            if skill_dir is not None:
                target = ctx.resolver.resolve(skill_dir)
                if target is None:
                    continue
                if current is not None and current.skill_path == target.path:
                    # 同じスキルをもう一度読み込んだ。エピソードは続き、呼び直しとして数える
                    current.signals['reinvoked'] += 1
                    if not current.truncated:
                        current.line_range[1], current.byte_range[1] = number, end
                    continue
                current = None
                earlier = last_by_skill.get(target.path)
                if earlier is not None:
                    # 別のスキルをはさんで同じスキルを呼んだ。ふつうの使い方でも起きるので、弱い手がかりにとどめる
                    earlier.signals['reinvoked_later'] += 1
                if not ctx.in_window(key) or ctx.excluded_cwd(rec.get('cwd')):
                    continue
                suffix = ('a%s-' % agent[:6]) if is_sub else ''
                current = make_episode(
                    ctx, target, episode_id='%s-%sL%d' % (session[:8], suffix, number),
                    cwd=rec.get('cwd'), session=session, source_file=path, line=number, byte=begin,
                    started_at=(key or '') + 'Z', is_subagent=is_sub,
                    entrypoint=str(rec.get('entrypoint') or ''))
                current.byte_range[1] = end
                episodes.append(current)
                last_by_skill[target.path] = current
                records = current.records = 1
                continue
            if current is None or current.truncated:
                continue
            if key is not None and key > ctx.until_key:
                break
            _count(current, rec, ctx)
            current.line_range[1], current.byte_range[1] = number, end
            records += 1
            current.records = records
            if records >= ctx.max_records:
                current.truncated = True
    for episode in episodes:
        episode.suspect = ctx.classify(episode)
    return episodes


def scan(ctx: ScanContext) -> HostResult:
    """期間内に更新されたログを読み、エピソードの列を返す。"""
    result = HostResult()
    for path in sorted(ctx.host.root.rglob('*.jsonl')):
        try:
            if path.stat().st_mtime < ctx.since_epoch:
                continue
            result.files += 1
            if 'subagents' not in path.relative_to(ctx.host.root).parts:
                result.sessions += 1
            result.episodes.extend(_scan_file(path, ctx))
        except OSError:
            result.unreadable_files += 1
    return result


# ---------------------------------------------------------------- 抜粋
# どの文も、先に伏せて（mask）から字数で切る。切ってから伏せると、切れ目にかかった語の一部が残る。

def _is_task_notification(rec: dict[str, Any]) -> bool:
    """バックグラウンドの作業の通知など、ハーネスが差し込んだ行か（人の入力でも、エージェントへの指示でもない）。"""
    origin = rec.get('origin')
    return isinstance(origin, dict) and origin.get('kind') == 'task-notification'


def _tool_line(block: dict[str, Any], mask: Mask) -> str:
    """ツールの名前と短い入力（Bash はコマンド、Read・Edit はパス）。"""
    name = str(block.get('name') or '?')
    data = block.get('input') if isinstance(block.get('input'), dict) else {}
    detail = ''
    for field_name in ('command', 'file_path', 'path', 'notebook_path', 'skill', 'pattern', 'description', 'url'):
        if isinstance(data.get(field_name), str):
            detail = data[field_name]
            break
    detail = clip(mask(' '.join(detail.split())), TOOL_INPUT_LIMIT)
    return 'TOOL %s: %s' % (name, detail) if detail else 'TOOL %s' % name


def _render_skill_load(text: str, episode: dict[str, Any], mask: Mask) -> str:
    """スキルの本文は入れず、置き場へのポインタに置き換える。ARGUMENTS の行は切って残す。"""
    line = mask('SKILL 読み込み: %s（本文は省略。置き場: %s）' % (episode['target'], episode['skill_path']))
    marker = '\nARGUMENTS:'
    if marker in text:
        arguments = ' '.join(text.rsplit(marker, 1)[1].split())
        line += '\nARGUMENTS: ' + clip(mask(arguments), ARGUMENTS_LIMIT)
    return line


def _render_record(rec: dict[str, Any], episode: dict[str, Any], mask: Mask) -> list[str]:
    """レコード 1 つを抜粋の行にする（thinking とツールの成功時の出力は入れない）。"""
    stamp = (ts_key(rec.get('timestamp')) or '')[11:19]
    out: list[str] = []
    if rec['type'] == 'assistant':
        for block in _blocks(rec):
            if block.get('type') == 'text' and str(block.get('text', '')).strip():
                out.append('ASSISTANT: ' + clip(mask(str(block['text']).strip()), ASSISTANT_TEXT_LIMIT))
            elif block.get('type') == 'tool_use':
                out.append(_tool_line(block, mask))
        # thinking は入れない
        return ['[%s] %s' % (stamp, item) for item in out]
    text = _text(rec)
    if _skill_dir(rec) is not None:
        return ['[%s] %s' % (stamp, _render_skill_load(text, episode, mask))]
    denial = rec.get('toolDenialKind')
    if denial:
        out.append('DENIED(%s)' % denial)
    for block in _blocks(rec):
        # ツールの成功時の出力は入れない
        if block.get('type') == 'tool_result' and block.get('is_error') is True and not denial:
            out.append('TOOL_ERROR: ' + clip(mask(_result_text(block).strip()), TOOL_ERROR_LIMIT))
    if _is_interrupt(rec, text):
        out.append('INTERRUPTED（利用者が割り込んだ）')
    elif rec.get('isMeta') is not True and text.strip() and not _is_task_notification(rec):
        if _is_human(rec):
            out.append('USER: ' + clip(mask(text.strip()), USER_TEXT_LIMIT))
        else:
            # 人が打ったのではない入力（サブエージェントへの指示など）
            out.append('INPUT: ' + clip(mask(text.strip()), ASSISTANT_TEXT_LIMIT))
    return ['[%s] %s' % (stamp, item) for item in out]


def render(episode: dict[str, Any], max_records: int, mask: Mask) -> str:
    """エピソードの範囲を読み直して、抜粋の本文を作る。文はレコードごとに伏せてから切る。"""
    begin, end = episode['byte_range']
    lines: list[str] = []
    count = 0
    with open(episode['source_file'], 'rb') as fh:
        fh.seek(begin)
        for _, _, line_end, line in _iter_records(fh):
            rec = _parse(line)
            if rec is not None:
                lines.extend(_render_record(rec, episode, mask))
                count += 1
            if line_end >= end or count >= max_records:
                break
    return '\n'.join(lines)
