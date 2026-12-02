# tools/wikiskill/config.py
"""設定（config/wikiskill.json）の読み込みと検査。誤りは UsageError（終了コード 2）で止める。"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .util import UsageError

MODES = ('proposable', 'observe_only')
ENGINES = ('claude', 'codex')

# 設定に無い項はこの値を使う
DEFAULTS: dict[str, Any] = {
    'observe_only_markers': ['plugins', 'synced', '.system'],
    'exclude_cwds': [],
    'protected_paths': [],
    'denylist_path': '',
    'first_run_lookback_days': 30,
    'max_skills_per_run': 4,
    'max_failure_traces': 5,
    'max_success_traces': 3,
    'trace_max_chars': 15000,
    'max_episode_records': 400,
    'tool_error_threshold': 3,
    'correction_phrases': [],
    'min_evidence_for_proposal': 3,
    'max_proposals_per_run': 2,
    'review_after_days': 28,
    'archive_after_days': 90,
    'raw_retention_days': 56,
    'log_retention_days': 3,
    'engine_order': ['claude', 'codex'],
    'engines': {},
}

_POSITIVE_INT_KEYS = (
    'first_run_lookback_days', 'max_skills_per_run', 'max_failure_traces', 'max_success_traces',
    'trace_max_chars', 'max_episode_records', 'tool_error_threshold', 'min_evidence_for_proposal',
    'max_proposals_per_run', 'review_after_days', 'archive_after_days', 'raw_retention_days',
    'log_retention_days',
)


def expand_path(value: str) -> Path:
    """`~` と環境変数を展開した Path を返す。"""
    return Path(os.path.expandvars(os.path.expanduser(str(value))))


@dataclass
class HostConfig:
    """取り込み元 1 つ（どのエージェントの記録か）。"""

    name: str
    enabled: bool
    log_type: str
    root: Path
    glob: str | None = None


@dataclass
class SkillRootConfig:
    """スキルの置き場 1 項。path（1 か所）か glob（当たったフォルダすべて）のどちらかを持つ。"""

    scope: str
    mode: str
    path: Path | None = None
    globs: list[str] = field(default_factory=list)
    aliases: list[Path] = field(default_factory=list)


@dataclass
class Config:
    """検査済みの設定。"""

    path: Path
    repo: Path
    values: dict[str, Any]
    hosts: dict[str, HostConfig]
    skill_roots: list[SkillRootConfig]

    def get(self, key: str) -> Any:
        """設定の値（無ければ既定値）。"""
        return self.values.get(key, DEFAULTS.get(key))

    @property
    def exclude_cwds(self) -> list[Path]:
        """読み飛ばす作業フォルダ。設定の値に、このリポジトリ自身を足したもの。"""
        return [expand_path(p) for p in self.get('exclude_cwds')] + [self.repo]

    @property
    def denylist_path(self) -> Path | None:
        """禁止語の一覧の場所。環境変数 WIKI_PRIVATE_DIR があればそちらを優先する。"""
        private = os.environ.get('WIKI_PRIVATE_DIR')
        if private:
            return Path(private) / 'denylist.txt'
        value = self.get('denylist_path')
        return expand_path(value) if value else None

    @property
    def log_retention_days(self) -> int:
        """道具のログの保持日数。環境変数 LOG_RETENTION_DAYS が最優先。"""
        env = os.environ.get('LOG_RETENTION_DAYS', '')
        if env.isdigit() and int(env) > 0:
            return int(env)
        return int(self.get('log_retention_days'))


def _fail(where: str, message: str) -> UsageError:
    """どの項が悪いかを添えた UsageError を作る。"""
    return UsageError('設定の誤り（%s）: %s' % (where, message))


def _load_hosts(raw: Any, known_types: tuple[str, ...]) -> dict[str, HostConfig]:
    """hosts を検査して HostConfig にする。"""
    if not isinstance(raw, dict) or not raw:
        raise _fail('hosts', 'host を 1 つ以上並べてください')
    hosts: dict[str, HostConfig] = {}
    for name, item in raw.items():
        where = 'hosts.%s' % name
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', str(name)):
            raise _fail(where, 'host の名前は英数字・-・_ だけにしてください')
        if not isinstance(item, dict) or not isinstance(item.get('log'), dict):
            raise _fail(where, 'enabled と log（type・root）が必要です')
        log = item['log']
        log_type = log.get('type')
        if log_type not in known_types:
            raise _fail(where + '.log.type', "知らない種類 '%s'（使えるのは %s）" % (log_type, ' / '.join(known_types)))
        if not log.get('root'):
            raise _fail(where + '.log.root', 'ログの場所がありません')
        enabled = bool(item.get('enabled', False))
        root = expand_path(log['root'])
        # 無効の host は存在を確かめない
        if enabled and not root.is_dir():
            raise _fail(where + '.log.root', '有効な host のログの場所がありません')
        hosts[name] = HostConfig(name=name, enabled=enabled, log_type=log_type, root=root, glob=log.get('glob'))
    return hosts


def _load_skill_roots(raw: Any) -> list[SkillRootConfig]:
    """skill_roots を検査して SkillRootConfig にする。"""
    if not isinstance(raw, list):
        raise _fail('skill_roots', '置き場の一覧（配列）が必要です')
    roots: list[SkillRootConfig] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        where = 'skill_roots[%d]' % index
        if not isinstance(item, dict):
            raise _fail(where, 'scope・path か glob・mode が必要です')
        scope = item.get('scope')
        if not isinstance(scope, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', scope):
            raise _fail(where + '.scope', 'scope は英数字・-・_ だけにしてください')
        if scope in seen:
            raise _fail(where + '.scope', "scope '%s' が重複しています" % scope)
        seen.add(scope)
        mode = item.get('mode', 'observe_only')
        if mode not in MODES:
            raise _fail(where + '.mode', "mode は %s のどちらかです（'%s'）" % (' / '.join(MODES), mode))
        has_path, has_glob = bool(item.get('path')), bool(item.get('glob'))
        if has_path == has_glob:
            raise _fail(where, 'path か glob のどちらか一方を指定してください')
        globs = item.get('glob') or []
        if isinstance(globs, str):
            globs = [globs]
        roots.append(SkillRootConfig(
            scope=scope, mode=mode,
            path=expand_path(item['path']) if has_path else None,
            globs=[str(expand_path(g)) for g in globs],
            aliases=[expand_path(a) for a in item.get('aliases') or []]))
    return roots


def load_config(path: Path, repo: Path, known_types: tuple[str, ...]) -> Config:
    """設定を読み、検査して返す。どの項が悪いかを示して UsageError で止める。"""
    try:
        with open(path, 'r', encoding='utf-8-sig') as fh:
            raw = json.load(fh)
    except FileNotFoundError as exc:
        raise UsageError('設定ファイルがありません: %s' % path) from exc
    except ValueError as exc:
        raise UsageError('設定ファイルが JSON として読めません: %s（%s）' % (path, exc)) from exc
    if not isinstance(raw, dict):
        raise _fail('全体', 'オブジェクトである必要があります')
    hosts = _load_hosts(raw.get('hosts'), known_types)
    roots = _load_skill_roots(raw.get('skill_roots', []))
    values = dict(DEFAULTS)
    values.update({k: v for k, v in raw.items() if k not in ('hosts', 'skill_roots')})
    for key in _POSITIVE_INT_KEYS:
        if not isinstance(values[key], int) or isinstance(values[key], bool) or values[key] <= 0:
            raise _fail(key, '1 以上の整数にしてください')
    for key in ('observe_only_markers', 'exclude_cwds', 'protected_paths', 'correction_phrases', 'engine_order'):
        if not isinstance(values[key], list) or not all(isinstance(v, str) for v in values[key]):
            raise _fail(key, '文字列の配列にしてください')
    if not values['engine_order'] or any(e not in ENGINES for e in values['engine_order']):
        raise _fail('engine_order', 'claude と codex を並べてください')
    if not isinstance(values['engines'], dict):
        raise _fail('engines', 'エンジンごとの設定（オブジェクト）にしてください')
    return Config(path=path, repo=repo, values=values, hosts=hosts, skill_roots=roots)
