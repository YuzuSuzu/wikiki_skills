# tools/wikiskill/sources/base.py
"""ログの種類（部品）に共通の型。入口は「期間を受け取り、エピソードの列を返す」。"""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..config import Config, HostConfig
from ..skills import SkillResolver, Target, path_key

SIGNAL_KEYS = ('user_rejected', 'rule_denied', 'tool_errors', 'interrupts',
               'correction_phrases', 'reinvoked', 'usage_limit', 'command_failed', 'reinvoked_later')
# 疑いの判定に使わない、弱い手がかり。reinvoked_later は「別のスキルをはさんで、同じセッションで同じスキルを
# もう一度呼んだ」数。ふつうの使い方でも起きるので、失敗の疑いにも成功の疑いにも響かせない
WEAK_SIGNAL_KEYS = ('reinvoked_later',)
# 文字列を伏せる関数（抜粋を作るときに、部品へ渡す）
Mask = Callable[[str], str]

SUSPECT_FAILURE = 'failure'
SUSPECT_SUCCESS = 'success'
SUSPECT_UNKNOWN = 'unknown'


def empty_signals() -> dict[str, int]:
    """全部 0 の手がかり。"""
    return {key: 0 for key in SIGNAL_KEYS}


@dataclass
class Episode:
    """スキル利用 1 回分。抜粋の frontmatter と scan の結果に、この形のまま出る。"""

    episode_id: str
    host: str
    skill: str
    target: str
    scope: str
    skill_path: str
    target_kind: str
    project: str
    session: str
    source_file: str
    line_range: list[int]
    byte_range: list[int]
    started_at: str
    is_subagent: bool = False
    entrypoint: str = ''
    signals: dict[str, int] = field(default_factory=empty_signals)
    suspect: str = SUSPECT_UNKNOWN
    evidence: str = 'skill_load'
    truncated: bool = False
    model: str = ''
    user_inputs: int = 0
    ended_normally: bool = False
    records: int = 0  # エピソードに入っているレコードの数（中身の薄いものを見分けるのに使う）

    def to_dict(self) -> dict[str, Any]:
        """JSON にできる dict。"""
        return asdict(self)


@dataclass
class HostResult:
    """host 1 つを読んだ結果。"""

    episodes: list[Episode] = field(default_factory=list)
    sessions: int = 0
    files: int = 0
    skipped_zst: int = 0
    unreadable_files: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class ScanContext:
    """部品に渡す、読み取りの条件。期間は UTC の 'YYYY-MM-DDTHH:MM:SS'（文字列で比べる）。"""

    host: HostConfig
    cfg: Config
    resolver: SkillResolver
    since_key: str
    until_key: str
    since_epoch: float
    until_epoch: float

    def __post_init__(self) -> None:
        """設定から、除外するフォルダ・言い直しの語句・上限を取り出しておく。"""
        self._excluded: list[str] = [path_key(p) for p in self.cfg.exclude_cwds]
        self._phrases: list[str] = [p.lower() for p in self.cfg.get('correction_phrases') if p]
        self.max_records: int = int(self.cfg.get('max_episode_records'))
        self.threshold: int = int(self.cfg.get('tool_error_threshold'))

    def in_window(self, key: str | None) -> bool:
        """timestamp が期間（since より後、until 以前）に入るか。"""
        return key is not None and self.since_key < key <= self.until_key

    def excluded_cwd(self, cwd: str | None) -> bool:
        """作業フォルダが読み飛ばす対象（その下を含む）か。"""
        if not cwd:
            return False
        key = path_key(cwd)
        return any(key == ex or key.startswith(ex + os.sep) for ex in self._excluded)

    def is_correction(self, text: str) -> bool:
        """利用者の入力が言い直しの語句に当たるか。"""
        lowered = text.lower()
        return any(p in lowered for p in self._phrases)

    def classify(self, episode: Episode) -> str:
        """手がかりから疑いを付ける（機械の当て推量。判定は保守役が抜粋を読んで行う）。"""
        s = episode.signals
        if (s['user_rejected'] or s['interrupts'] or s['correction_phrases'] or s['reinvoked']
                or s['tool_errors'] >= self.threshold or s['command_failed'] >= self.threshold):
            return SUSPECT_FAILURE
        strong = [value for key, value in s.items() if key not in WEAK_SIGNAL_KEYS]
        if not any(strong) and (episode.user_inputs >= 1 or episode.ended_normally):
            return SUSPECT_SUCCESS
        return SUSPECT_UNKNOWN


def make_episode(ctx: ScanContext, target: Target, *, episode_id: str, cwd: str | None, session: str,
                 source_file: Path, line: int, byte: int, started_at: str, **more: Any) -> Episode:
    """共通の項を埋めた Episode を作る。"""
    project = Path(cwd.replace('\\', '/')).name if cwd else ''
    return Episode(
        episode_id=episode_id, host=ctx.host.name, skill=target.name, target=target.display,
        scope=target.scope, skill_path=target.path, target_kind=target.mode, project=project,
        session=session[:8], source_file=str(source_file).replace('\\', '/'),
        line_range=[line, line], byte_range=[byte, byte], started_at=started_at, **more)
