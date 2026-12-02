# tools/wikiskill/skills.py
"""スキルの置き場（skill_roots）と target の解決、置き場のハッシュ。

target は実体のフォルダ（リンクを解決したパス）で識別し、表示は `<scope>:<名前>`。
"""
from __future__ import annotations

import glob
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config
from .util import fwd

SKILL_FILE = 'SKILL.md'


@dataclass(frozen=True)
class Target:
    """置き場のスキル 1 本。"""

    scope: str
    name: str
    path: str  # 実体のフォルダ（/ 区切り）
    mode: str  # proposable / observe_only

    @property
    def display(self) -> str:
        """表示用の ID（`<scope>:<名前>`）。"""
        return '%s:%s' % (self.scope, self.name)


@dataclass
class Root:
    """展開済みの置き場 1 つ。"""

    scope: str
    path: Path
    real: Path
    mode: str
    aliases: list[Path]


def real_path(path: Path | str) -> Path:
    """リンク（シンボリックリンク・ジャンクション）を解決したパス。無いパスでも、ある所まで解決する。"""
    return Path(os.path.realpath(str(path)))


def path_key(path: Path | str) -> str:
    """比較用のキー（Windows では大文字小文字と区切りの違いを無視する）。"""
    return os.path.normcase(os.path.normpath(str(path)))


def split_display(display: str) -> tuple[str, str]:
    """`<scope>:<名前>` を (scope, 名前) に分ける。scope に ':' が入っていてもよい。"""
    scope, _, name = display.rpartition(':')
    return scope, name


class SkillResolver:
    """スキルのフォルダから target を決める。"""

    def __init__(self, cfg: Config) -> None:
        """設定の置き場を展開し、今あるスキルを設定の順に登録する。"""
        self._markers: set[str] = {m.lower() for m in cfg.get('observe_only_markers')}
        self.roots: list[Root] = self._expand_roots(cfg)
        self._by_real: dict[str, Target] = {}
        self._display_owner: dict[str, str] = {}
        self._installed: list[Target] | None = None
        # 設定の順に登録しておく（同じ実体を複数の置き場が指すとき、先の置き場の scope にそろえるため）
        self.installed()

    @staticmethod
    def _expand_roots(cfg: Config) -> list[Root]:
        """skill_roots を、実在するフォルダごとの Root に展開する。"""
        roots: list[Root] = []
        seen_real: set[str] = set()
        used_scopes: dict[str, int] = {}
        for item in cfg.skill_roots:
            if item.path is not None:
                real = real_path(item.path)
                roots.append(Root(item.scope, item.path, real, item.mode, list(item.aliases)))
                seen_real.add(path_key(real))
                continue
            for pattern in item.globs:
                for match in sorted(glob.glob(pattern)):
                    found = Path(match)
                    if not found.is_dir():
                        continue
                    real = real_path(found)
                    key = path_key(real)
                    existing = next((r for r in roots if path_key(r.real) == key), None)
                    if existing is not None:
                        # 同じ実体を指す別の入口（リンク）。入口として覚えるだけで、置き場は増やさない
                        existing.aliases.append(found)
                        continue
                    # 表示名は「.claude や .agents の 1 つ上のフォルダ名」
                    project = found.parent.parent.name or found.parent.name
                    scope = '%s:%s' % (item.scope, project)
                    used_scopes[scope] = used_scopes.get(scope, 0) + 1
                    if used_scopes[scope] > 1:
                        scope = '%s~%d' % (scope, used_scopes[scope])
                    roots.append(Root(scope, found, real, item.mode, []))
                    seen_real.add(key)
        return roots

    # ------------------------------------------------------------ 解決

    def _match_root(self, candidates: list[Path]) -> tuple[Root, str] | None:
        """候補のパスがどの置き場の下にあるかを探す。(置き場, 置き場からの相対パス) を返す。"""
        best: tuple[int, Root, str] | None = None
        for cand in candidates:
            ckey = path_key(cand)
            cstr = os.path.normpath(str(cand))
            for root in self.roots:
                for base in (root.real, root.path, *root.aliases):
                    bkey = path_key(base)
                    if ckey.startswith(bkey + os.sep) and (best is None or len(bkey) > best[0]):
                        best = (len(bkey), root, cstr[len(bkey) + 1:])
            if best is not None:
                return best[1], best[2]
        return None

    def has_marker(self, *paths: Path) -> bool:
        """パスに観察だけの印（plugins・synced・.system など）が入っているか。"""
        return any(part.lower() in self._markers for p in paths for part in p.parts)

    @staticmethod
    def _unlisted_scope(path: Path) -> str:
        """どの置き場にも当たらないフォルダの scope。プラグインは `plugin:<名前>/<版>`（メールアドレスの検査に当たらないよう @ は使わない）。"""
        parts = list(path.parts)
        lowered = [p.lower() for p in parts]
        if 'plugins' in lowered:
            i = lowered.index('plugins')
            if len(parts) > i + 3 and lowered[i + 1] == 'cache':
                plugin = parts[i + 3]
                if len(parts) > i + 5 and lowered[i + 5] == 'skills':
                    return 'plugin:%s/%s' % (plugin, parts[i + 4])
                return 'plugin:%s' % plugin
            return 'plugin'
        return 'unlisted'

    def resolve(self, skill_dir: Path | str, known_only: bool = False) -> Target | None:
        """スキルのフォルダから target を決める。

        known_only=True のときは、設定の置き場の下にあるものだけを返す（無ければ None）。
        """
        lexical = Path(os.path.abspath(os.path.normpath(str(skill_dir))))
        real = real_path(lexical)
        matched = self._match_root([real, lexical])
        if matched is not None:
            # 別名（aliases）の入口から来たパスも、置き場の実体の下のパスにそろえる
            real = real_path(matched[0].real / matched[1])
        key = path_key(real)
        if matched is None and known_only:
            # 置き場の外のフォルダ。ほかの host が先に解決して覚えていても、ここでは拾わない（読み順で結果を変えない）
            return None
        cached = self._by_real.get(key)
        if cached is not None:
            return cached
        if matched is None:
            scope, name, mode = self._unlisted_scope(lexical), lexical.name, 'observe_only'
        else:
            root, rel = matched
            scope, name = root.scope, fwd(rel)
            mode = 'observe_only' if self.has_marker(lexical, real) else root.mode
        # 実体が別なのに表示が同じになるときは、後から来たほうに印を付ける
        base_name, n = name, 1
        while self._display_owner.get('%s:%s' % (scope, name), key) != key:
            n += 1
            name = '%s~%d' % (base_name, n)
        target = Target(scope=scope, name=name, path=fwd(real), mode=mode)
        self._display_owner[target.display] = key
        self._by_real[key] = target
        return target

    # ------------------------------------------------------------ 一覧

    def installed(self) -> list[Target]:
        """置き場に今あるスキル（SKILL.md を持つフォルダ。2 階層まで）の一覧。"""
        if self._installed is not None:
            return self._installed
        found: list[Target] = []
        seen: set[str] = set()
        for root in self.roots:
            if not root.real.is_dir():
                continue
            level1 = sorted(p for p in _iter_dirs(root.path if root.path.is_dir() else root.real))
            for child in level1:
                dirs = [child] if (child / SKILL_FILE).is_file() else [
                    g for g in sorted(_iter_dirs(child)) if (g / SKILL_FILE).is_file()]
                for skill_dir in dirs:
                    target = self.resolve(skill_dir)
                    if target is not None and target.path not in seen:
                        seen.add(target.path)
                        found.append(target)
        self._installed = found
        return found

    def find(self, name: str, scope: str | None = None) -> list[Target]:
        """名前（と scope）に当たる、今あるスキル。"""
        hits = [t for t in self.installed() if t.name == name or t.name.rsplit('/', 1)[-1] == name]
        if scope:
            hits = [t for t in hits if t.scope == scope]
        return hits

    def by_display(self, display: str) -> Target | None:
        """`<scope>:<名前>` に当たる、今あるスキル。"""
        return next((t for t in self.installed() if t.display == display), None)

    def preferred_for_host(self, name: str, host_root: Path, cwd: str | None = None) -> Target | None:
        """名前だけが分かっているとき（言及・メモ）の target を 1 つ選ぶ。

        優先順: 作業フォルダのプロジェクトの置き場 → その host の置き場（ログの場所の隣の skills）→ 設定の順。
        """
        hits = self.find(name)
        if not hits:
            return None
        if cwd:
            ckey = path_key(cwd) + os.sep
            for target in hits:
                # 置き場の 2 つ上（<project>/.claude/skills の <project>）が cwd を含むか
                project_dir = path_key(Path(target.path).parent.parent.parent) + os.sep
                if target.scope.startswith('project') and ckey.startswith(project_dir):
                    return target
        # その host の置き場 = ログの場所の隣の skills（例: ~/.codex/sessions の隣の ~/.codex/skills）
        beside = host_root.parent / 'skills'
        wanted = {path_key(beside), path_key(real_path(beside))}
        for root in self.roots:
            if wanted.intersection(path_key(p) for p in (root.real, root.path, *root.aliases)):
                for target in hits:
                    if target.scope == root.scope:
                        return target
        return hits[0]


def _iter_dirs(path: Path) -> list[Path]:
    """直下のフォルダ（読めなければ空）。"""
    try:
        return [p for p in path.iterdir() if p.is_dir() and p.name != '.git']
    except OSError:
        return []


def skills_hash(resolver: SkillResolver) -> dict[str, Any]:
    """置き場の下の全ファイルのハッシュの一覧（バッチが実行の前後で比べる）。

    digest は全ファイル、guarded_digest は観察だけの印のフォルダ（synced・.system・plugins）を除いたもの。
    印のフォルダはハーネス自身が実行中にも書き換える（Claude Code の同期など）ので、
    「無人実行がスキル本体を書き換えていないか」の比較には guarded_digest を使う。
    """
    files: dict[str, str] = {}
    guarded: list[str] = []
    roots: list[dict[str, Any]] = []
    for root in resolver.roots:
        count = 0
        if root.real.is_dir():
            for dirpath, dirnames, filenames in os.walk(root.real):
                dirnames[:] = sorted(d for d in dirnames if d != '.git')
                for name in sorted(filenames):
                    path = Path(dirpath) / name
                    inner = path.relative_to(root.real)
                    rel = '%s/%s' % (root.scope, inner.as_posix())
                    try:
                        files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
                    except OSError:
                        files[rel] = 'unreadable'
                    if not resolver.has_marker(inner):
                        guarded.append(rel)
                    count += 1
        roots.append({'scope': root.scope, 'path': fwd(root.real), 'mode': root.mode,
                      'exists': root.real.is_dir(), 'files': count})

    def digest_of(names: list[str]) -> str:
        """ファイル名とハッシュの並びから、1 つのハッシュを作る。"""
        digest = hashlib.sha256()
        for rel in sorted(names):
            digest.update(('%s\0%s\n' % (rel, files[rel])).encode('utf-8'))
        return digest.hexdigest()

    return {'digest': digest_of(list(files)), 'guarded_digest': digest_of(guarded),
            'guarded_files': len(guarded), 'roots': roots, 'files': dict(sorted(files.items()))}
