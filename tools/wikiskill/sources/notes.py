# tools/wikiskill/sources/notes.py
"""決まった形式を持たないフォルダ（エージェントや利用者が書いたテキスト）を読む部品。

期間内に更新されたファイル 1 つ = 証拠 1 件。スキルとの対応は、frontmatter の `skill:` か、
本文に出てくる既知のスキル名で付ける。成否の手がかりは数えない（suspect は常に不明、evidence は note）。
"""
from __future__ import annotations

import datetime
import re
from pathlib import Path
from typing import Any

from ..skills import Target
from ..util import parse_frontmatter, read_text
from .base import SUSPECT_UNKNOWN, HostResult, Mask, ScanContext, make_episode

DEFAULT_GLOB = '**/*.md'
MAX_NOTE_BYTES = 2_000_000
MIN_NAME = 4


def _target_for(text: str, ctx: ScanContext, cwd: str) -> Target | None:
    """メモがどのスキルの話かを決める。"""
    meta, body, _ = parse_frontmatter(text)
    named = str((meta or {}).get('skill') or '').strip()
    if named:
        if ':' in named:
            exact = ctx.resolver.by_display(named)
            if exact is not None:
                return exact
            named = named.rsplit(':', 1)[1]
        return ctx.resolver.preferred_for_host(named, ctx.host.root, cwd)
    # 本文にいちばん多く出てくる既知のスキル名を採る
    best: tuple[int, str] | None = None
    for name in sorted({t.name.rsplit('/', 1)[-1] for t in ctx.resolver.installed()}):
        if len(name) < MIN_NAME:
            continue
        count = len(re.findall(r'(?<![\w./\\-])' + re.escape(name) + r'(?![\w/\\-])', body))
        if count and (best is None or count > best[0]):
            best = (count, name)
    return ctx.resolver.preferred_for_host(best[1], ctx.host.root, cwd) if best else None


def scan(ctx: ScanContext) -> HostResult:
    """期間内に更新されたファイルを、1 つ 1 件のエピソードとして返す。"""
    result = HostResult()
    unmatched = 0
    for path in sorted(ctx.host.root.glob(ctx.host.glob or DEFAULT_GLOB)):
        try:
            if not path.is_file():
                continue
            stat = path.stat()
            if not ctx.since_epoch < stat.st_mtime <= ctx.until_epoch or stat.st_size > MAX_NOTE_BYTES:
                continue
            result.files += 1
            text = read_text(path)
        except (OSError, UnicodeDecodeError):
            result.unreadable_files += 1
            continue
        target = _target_for(text, ctx, str(path.parent))
        if target is None:
            unmatched += 1
            continue
        result.sessions += 1
        started = datetime.datetime.fromtimestamp(stat.st_mtime, datetime.timezone.utc)
        episode = make_episode(
            ctx, target, episode_id='note-%s-%d' % (re.sub(r'[^A-Za-z0-9]+', '', path.stem)[:12] or 'x', result.sessions),
            cwd=str(path.parent), session=path.stem, source_file=path, line=1, byte=0,
            started_at=started.strftime('%Y-%m-%dT%H:%M:%SZ'), evidence='note')
        episode.line_range[1] = text.count('\n') + 1
        episode.records = max(episode.line_range[1], 1)
        episode.byte_range[1] = stat.st_size
        episode.suspect = SUSPECT_UNKNOWN
        result.episodes.append(episode)
    result.extra['unmatched_notes'] = unmatched
    return result


def render(episode: dict[str, Any], max_records: int, mask: Mask) -> str:
    """メモの本文（伏せたもの）。字数の上限は sample が掛ける。"""
    return mask('NOTE（%s のメモ。成否の手がかりは数えていない）\n\n%s' % (
        episode['target'], read_text(Path(episode['source_file']))))
