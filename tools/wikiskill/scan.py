# tools/wikiskill/scan.py
"""scan / sample / commit-state の本体。ログは複製せず、抜粋はポインタ（元ファイルと行の範囲）を持つ。"""
from __future__ import annotations

import datetime
import json
import re
import shutil
from pathlib import Path
from typing import Any

from . import wiki
from .config import Config
from .privacy import Privacy, load_privacy
from .skills import SkillResolver, split_display
from .sources import REGISTRY
from .sources.base import SUSPECT_FAILURE, SUSPECT_SUCCESS, SUSPECT_UNKNOWN, HostResult, ScanContext
from .util import (CheckFailed, UsageError, clip_middle, format_frontmatter, fwd, iso_utc, key_to_dt, now_utc,
                   read_json, slug, ts_key, write_json, write_text)

STATE_FILE = 'state.json'
COPY_MAX_BYTES = 512 * 1024
COPY_SKIP_DIRS = {'.git', 'node_modules', '__pycache__'}
# これよりレコードの少ないエピソードは、中身がほとんど無いので、抜粋の選択で後ろへ回す
THIN_EPISODE_RECORDS = 5
# host の読み取りで起こりうる失敗。ここで受けて、その host だけを errors に入れる
_HOST_ERRORS = (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError)
_RUN_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')
# 道具が自分で付ける run ID の形（YYYYMMDD-HHMMSS で始まる）。剪定はこの形の名前だけを消す
_AUTO_RUN_ID_RE = re.compile(r'^(\d{8})-\d{6}(?:-\d+)?$')


def check_run_id(run_id: str) -> str:
    """run ID の形を確かめる（パスの区切りや .. を通さない）。形が違えば UsageError。"""
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id) or '..' in run_id:
        raise UsageError('run ID の形が正しくありません（英数字で始まり、英数字・.・_・- だけ）')
    return run_id


# ---------------------------------------------------------------- 状態

def load_state(raw: Path) -> dict[str, Any]:
    """raw/state.json（どこまで読んだか）。無ければ空。"""
    state = read_json(raw / STATE_FILE, default={})
    return state if isinstance(state, dict) else {}


def read_answer_ids(raw: Path) -> set[str]:
    """保守役がもう読んだ回答（質問の ID）。"""
    ids = load_state(raw).get('read_answers')
    return {str(i) for i in ids} if isinstance(ids, list) else set()


def forget_read_answer(raw: Path, question_id: str) -> None:
    """回答が書き直されたとき、「読んだ」の記録から外す（次の週次でもう一度読ませるため）。"""
    state = load_state(raw)
    ids = state.get('read_answers')
    if isinstance(ids, list) and question_id in ids:
        state['read_answers'] = [i for i in ids if i != question_id]
        write_json(raw / STATE_FILE, state)


def commit_state(raw: Path, run_id: str) -> dict[str, Any]:
    """scan の結果の until まで読んだことにする。週次バッチが取り込みに成功したあとにだけ呼ぶ。

    読めなかった host は進めない（次回、その host だけ同じ期間を読み直す）。
    その実行で保守役に渡した「新しい回答」は、読んだものとして記録する。
    """
    check_run_id(run_id)
    scan = read_json(raw / 'scan' / ('%s.json' % run_id))
    if not isinstance(scan, dict) or not scan.get('until'):
        raise UsageError('scan の結果がありません: %s' % run_id)
    state = load_state(raw)
    hosts = state.get('hosts') if isinstance(state.get('hosts'), dict) else {}
    advanced: list[str] = []
    held: list[str] = []
    for name, info in (scan.get('hosts') or {}).items():
        if not isinstance(info, dict) or not info.get('enabled'):
            continue
        if info.get('error'):
            # 読めなかった host。前回までの位置（無ければ、その実行が読もうとした since）で止めておく
            hosts.setdefault(name, info.get('since') or scan.get('since'))
            held.append(name)
        else:
            hosts[name] = scan['until']
            advanced.append(name)
    manifest = read_json(raw / 'traces' / run_id / 'manifest.json', default={})
    new_answers = manifest.get('answered_question_ids') if isinstance(manifest, dict) else None
    read_answers = sorted(read_answer_ids(raw) | {str(i) for i in (new_answers or [])})
    state.update({'version': 2, 'scanned_until': scan['until'], 'hosts': hosts, 'read_answers': read_answers,
                  'last_committed_run': run_id, 'committed_at': iso_utc(now_utc())})
    write_json(raw / STATE_FILE, state)
    return {'ok': True, 'run_id': run_id, 'scanned_until': scan['until'], 'advanced_hosts': advanced,
            'held_hosts': held, 'read_answers': read_answers, 'state_file': fwd(raw / STATE_FILE)}


# ---------------------------------------------------------------- scan

def _new_run_id(raw: Path) -> str:
    """今の時刻から run ID を作る（同じ秒に重なったら連番を付ける）。"""
    base = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    run_id, n = base, 1
    while (raw / 'scan' / ('%s.json' % run_id)).exists():
        n += 1
        run_id = '%s-%d' % (base, n)
    return run_id


def _host_since(state: dict[str, Any], cfg: Config, name: str, since: datetime.datetime | None,
                until: datetime.datetime) -> tuple[datetime.datetime, str]:
    """host ごとに、どこから読むかを決める。引数 → その host の前回の位置 → 全体の前回の位置 → 初回の遡り日数。"""
    if since is not None:
        return since, 'argument'
    hosts = state.get('hosts') if isinstance(state.get('hosts'), dict) else None
    key = ts_key(hosts.get(name)) if hosts is not None else ts_key(state.get('scanned_until'))
    if key:
        return key_to_dt(key), 'state'
    # 初めて読む host（あとから足した host を含む）
    return until - datetime.timedelta(days=int(cfg.get('first_run_lookback_days'))), 'first_run'


def _suspect_counts(episodes: list[dict[str, Any]]) -> dict[str, int]:
    """疑いの内訳（failure / success / unknown）。"""
    counts = {SUSPECT_FAILURE: 0, SUSPECT_SUCCESS: 0, SUSPECT_UNKNOWN: 0}
    for episode in episodes:
        counts[episode['suspect']] = counts.get(episode['suspect'], 0) + 1
    return counts


def _skill_summary(episodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """スキル別の件数（失敗の疑いが多い順）。"""
    by_target: dict[str, dict[str, Any]] = {}
    for episode in episodes:
        item = by_target.setdefault(episode['target'], {
            'target': episode['target'], 'mode': episode['target_kind'], 'episodes': 0,
            SUSPECT_FAILURE: 0, SUSPECT_SUCCESS: 0, SUSPECT_UNKNOWN: 0, 'subagent': 0, 'hosts': {}})
        item['episodes'] += 1
        item[episode['suspect']] += 1
        item['subagent'] += 1 if episode['is_subagent'] else 0
        item['hosts'][episode['host']] = item['hosts'].get(episode['host'], 0) + 1
    # 失敗の疑いが多い順。同数なら、提案できる置き場のスキルを先にする
    return sorted(by_target.values(), key=lambda s: (
        -s[SUSPECT_FAILURE], s['mode'] != 'proposable', -s['episodes'], s['target']))


def _public_summary(summary: dict[str, Any], privacy: Privacy) -> dict[str, Any]:
    """stdout とバッチのログに出す要約。スキル名とエラー文は伏せる（一覧が読めないときは名前を出さない）。"""
    public = json.loads(json.dumps(summary))
    if not privacy.loaded:
        public['skills'] = []
        public['skills_hidden'] = '禁止語の一覧が読めないため、スキル名は出していません'
    for skill in public['skills']:
        skill['target'] = privacy.mask(skill['target'])
    for item in public['errors']:
        item['error'] = privacy.mask(item['error']) if privacy.loaded else item['error'].split(':', 1)[0]
    for info in public['hosts'].values():
        if info.get('error'):
            info['error'] = privacy.mask(info['error']) if privacy.loaded else info['error'].split(':', 1)[0]
    return public


def run_scan(raw: Path, cfg: Config, since: datetime.datetime | None = None,
             until: datetime.datetime | None = None, run_id: str | None = None) -> dict[str, Any]:
    """有効な host を全部読み、結果を raw/scan/<run-id>.json に書いて要約を返す。state は書き換えない。"""
    until_dt = until or now_utc()
    run_id = check_run_id(run_id) if run_id else _new_run_id(raw)
    state = load_state(raw)
    resolver = SkillResolver(cfg)
    episodes: list[dict[str, Any]] = []
    hosts: dict[str, Any] = {}
    errors: list[dict[str, str]] = []
    sinces: list[tuple[datetime.datetime, str]] = []
    for name, host in cfg.hosts.items():
        info: dict[str, Any] = {'enabled': host.enabled, 'log_type': host.log_type}
        hosts[name] = info
        if not host.enabled:
            continue
        since_dt, since_from = _host_since(state, cfg, name, since, until_dt)
        sinces.append((since_dt, since_from))
        info.update({'since': iso_utc(since_dt), 'since_from': since_from})
        ctx = ScanContext(host=host, cfg=cfg, resolver=resolver,
                          since_key=since_dt.strftime('%Y-%m-%dT%H:%M:%S'),
                          until_key=until_dt.strftime('%Y-%m-%dT%H:%M:%S'),
                          since_epoch=since_dt.timestamp(), until_epoch=until_dt.timestamp())
        try:
            result: HostResult = REGISTRY[host.log_type].scan(ctx)
        except _HOST_ERRORS as exc:
            # その host だけを失敗として記録し、ほかの host は読み続ける
            info['error'] = '%s: %s' % (type(exc).__name__, str(exc)[:200])
            errors.append({'host': name, 'error': info['error']})
            continue
        found = [e.to_dict() for e in result.episodes]
        episodes.extend(found)
        info.update({'sessions': result.sessions, 'files': result.files, 'episodes': len(found),
                     'suspect': _suspect_counts(found), 'skipped_zst': result.skipped_zst,
                     'unreadable_files': result.unreadable_files, **result.extra})
    # 全体の since は、いちばん古い host のもの（host ごとの値は hosts.<名前>.since）
    first = min(sinces, key=lambda item: item[0]) if sinces else (until_dt, 'argument')
    summary: dict[str, Any] = {
        'run_id': run_id, 'since': iso_utc(first[0]), 'until': iso_utc(until_dt), 'since_from': first[1],
        'generated_at': iso_utc(now_utc()),
        'totals': {'episodes': len(episodes), **_suspect_counts(episodes),
                   'skipped_zst': sum(h.get('skipped_zst', 0) for h in hosts.values())},
        'hosts': hosts, 'skills': _skill_summary(episodes), 'errors': errors,
    }
    scan_file = raw / 'scan' / ('%s.json' % run_id)
    # scan の結果そのものは、抜粋を作るために本当の名前とパスを持つ（無人の LLM には読ませない）
    write_json(scan_file, {**summary, 'episodes': episodes})
    public = _public_summary(summary, load_privacy(cfg))
    public['scan_file'] = fwd(scan_file)
    return public


# ---------------------------------------------------------------- sample

def _latest_run(raw: Path) -> str:
    """いちばん新しい scan の run ID。"""
    files = sorted(p.stem for p in (raw / 'scan').glob('*.json')) if (raw / 'scan').is_dir() else []
    if not files:
        raise UsageError('scan の結果がありません。先に scan を実行してください')
    return files[-1]


def _pick(episodes: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """新しい順。ただし、中身のあるものを中身のほとんど無いものより、本体のセッションをサブエージェントより、
    読んだ跡を言及より優先する。"""
    newest = sorted(episodes, key=lambda e: e['started_at'], reverse=True)
    return sorted(newest, key=lambda e: (
        e.get('records', THIN_EPISODE_RECORDS) < THIN_EPISODE_RECORDS, e['is_subagent'],
        e.get('evidence') == 'mention'))[:limit]


def _choose_targets(scan: dict[str, Any], by_target: dict[str, list[dict[str, Any]]], cfg: Config,
                    privacy: Privacy) -> list[str]:
    """抜粋を作るスキルを選ぶ。失敗の疑いが多い順に max_skills_per_run 本。

    ただし、失敗の疑いのあるエピソードを持つ有効な host ごとに、その host の提案できるスキルを最低 1 枠入れる
    （利用の少ない host が抜粋から漏れないように。入っていなければ、後ろの枠から置き換える）。
    """
    limit = int(cfg.get('max_skills_per_run'))
    ranked = [s['target'] for s in scan.get('skills', []) if s['target'] in by_target]
    chosen = ranked[:limit]

    def failures(target: str, host: str) -> int:
        """そのスキルの、その host での失敗の疑いの数。"""
        return sum(1 for e in by_target[target] if e['host'] == host and e['suspect'] == SUSPECT_FAILURE)

    def usable(target: str, host: str) -> bool:
        """その host の失敗の疑いを持つ、提案できる（名前も伏せられていない）スキルか。"""
        first = by_target[target][0]
        return (first['target_kind'] == 'proposable' and privacy.mask(target) == target
                and failures(target, host) > 0)

    protected: set[str] = set()
    for host, config in cfg.hosts.items():
        if not config.enabled:
            continue
        present = next((t for t in chosen if usable(t, host)), None)
        if present is not None:
            protected.add(present)
            continue
        candidates = sorted((t for t in ranked if usable(t, host)), key=lambda t: -failures(t, host))
        if not candidates:
            continue
        if len(chosen) < limit:
            chosen.append(candidates[0])
        else:
            slot = next((i for i in reversed(range(len(chosen))) if chosen[i] not in protected), None)
            if slot is None:
                continue
            chosen[slot] = candidates[0]
        protected.add(candidates[0])
    return chosen


def _trace_text(episode: dict[str, Any], cfg: Config, body: str, privacy: Privacy) -> str:
    """抜粋 1 件（frontmatter + 本文）。全体で trace_max_chars 字以内にする。

    本文は、部品がレコードごとに伏せてから切っている。ここでは frontmatter を伏せ（プロジェクト名やパスに
    禁止語が入ることがある）、全体の中略を 1 回だけ掛ける。伏せる前に切ると、切れ目にかかった語の一部が残る。
    """
    front = privacy.mask(format_frontmatter([(key, episode.get(key)) for key in (
        'episode_id', 'host', 'skill', 'target', 'skill_path', 'target_kind', 'project', 'session',
        'source_file', 'line_range', 'started_at', 'is_subagent', 'entrypoint', 'signals', 'suspect',
        'evidence')]))
    limit = int(cfg.get('trace_max_chars'))
    return front + clip_middle(body, max(limit - len(front) - 1, 0)) + '\n'


def _copy_skill(source: Path, dest: Path) -> int:
    """スキルのフォルダを写す（無人の LLM が本物の置き場に触れずに読めるように）。写した数を返す。"""
    if not source.is_dir():
        return 0
    copied = 0
    for path in sorted(source.rglob('*')):
        rel = path.relative_to(source)
        if not path.is_file() or COPY_SKIP_DIRS.intersection(rel.parts):
            continue
        try:
            if path.stat().st_size > COPY_MAX_BYTES:
                continue
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest / rel)
            copied += 1
        except OSError:
            continue
    return copied


def _prune(raw: Path, keep_days: int, today: datetime.date) -> list[str]:
    """保持日数（既定 8 週）より古い抜粋・スキルの写し・scan の結果を消す。

    消すのは、道具が付けた run ID の形（YYYYMMDD-HHMMSS）の名前だけ。それ以外の名前には触らない。
    """
    removed: list[str] = []
    for folder in ('traces', 'skills', 'scan'):
        base = raw / folder
        if not base.is_dir():
            continue
        for path in sorted(base.iterdir()):
            match = _AUTO_RUN_ID_RE.match(path.stem if path.is_file() else path.name)
            if not match or (path.is_file() and path.suffix != '.json'):
                continue
            try:
                made = datetime.datetime.strptime(match.group(1), '%Y%m%d').date()
                if (today - made).days <= keep_days:
                    continue
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink()
                removed.append('%s/%s' % (folder, path.name))
            except (OSError, ValueError):
                continue
    return removed


def run_sample(raw: Path, cfg: Config, today: datetime.date, run_id: str | None = None) -> dict[str, Any]:
    """scan の結果から抜粋を作り、対象スキルの今の本文を写す。"""
    run_id = check_run_id(run_id) if run_id else _latest_run(raw)
    scan = read_json(raw / 'scan' / ('%s.json' % run_id))
    if not isinstance(scan, dict):
        raise UsageError('scan の結果がありません: %s' % run_id)
    privacy = load_privacy(cfg)
    if not privacy.loaded:
        # 伏せられない抜粋を LLM に渡さない（guard と同じく、読めなければ不合格）
        raise CheckFailed('sample', {'ok': False, 'run_id': run_id, 'denylist_loaded': False, 'traces': 0, 'message':
                          '禁止語の一覧が読めないため、抜粋を作りませんでした（denylist_path か WIKI_PRIVATE_DIR を確かめてください）'})
    max_records = int(cfg.get('max_episode_records'))
    by_target: dict[str, list[dict[str, Any]]] = {}
    for episode in scan.get('episodes', []):
        by_target.setdefault(episode['target'], []).append(episode)
    traces_dir = raw / 'traces' / run_id
    skills_dir = raw / 'skills' / run_id
    manifest: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    written = 0
    for target in _choose_targets(scan, by_target, cfg, privacy):
        episodes = by_target.get(target, [])
        first = episodes[0]
        # スキルの名前や置き場そのものが検査に当たるときは、伏せた名前で扱い、観察だけにする
        shown = privacy.mask(target)
        hidden = shown != target
        scope_shown, name_shown = split_display(shown) if hidden else (first['scope'], first['skill'])
        folder = Path(slug(scope_shown)) / slug(name_shown)
        picked = (
            _pick([e for e in episodes if e['suspect'] == SUSPECT_FAILURE], int(cfg.get('max_failure_traces')))
            + _pick([e for e in episodes if e['suspect'] == SUSPECT_SUCCESS], int(cfg.get('max_success_traces')))
            # メモ（notes）は成否が付かないので、成功と同じ数だけ別枠で入れる
            + _pick([e for e in episodes if e.get('evidence') == 'note'], int(cfg.get('max_success_traces'))))
        entries: list[dict[str, Any]] = []
        for episode in picked:
            module = REGISTRY[cfg.hosts[episode['host']].log_type]
            try:
                body = module.render(episode, max_records, privacy.mask)
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                skipped.append({'episode_id': episode['episode_id'], 'reason': type(exc).__name__})
                continue
            rel = folder / ('%s-%s.md' % (slug(episode['host']), slug(episode['episode_id'])))
            write_text(traces_dir / rel, _trace_text(episode, cfg, body, privacy))
            written += 1
            entries.append({'file': fwd(Path('traces') / run_id / rel), 'episode_id': episode['episode_id'],
                            'host': episode['host'], 'suspect': episode['suspect'],
                            'evidence': episode.get('evidence'), 'is_subagent': episode['is_subagent'],
                            'started_at': episode['started_at']})
        # 名前を伏せたスキルは、本文にも名前が出るので写さない
        copied = 0 if hidden else _copy_skill(Path(first['skill_path']), skills_dir / folder)
        manifest.append({'target': shown, 'mode': 'observe_only' if hidden else first['target_kind'],
                         'skill_path': privacy.mask(first['skill_path']), 'name_hidden': hidden,
                         'skill_copy': fwd(Path('skills') / run_id / folder) if copied else None,
                         'copied_files': copied, 'episodes': len(episodes), 'traces': entries})
    summary = _public_summary({k: v for k, v in scan.items() if k != 'episodes'}, privacy)
    traces_dir.mkdir(parents=True, exist_ok=True)
    # LLM が読む要約も伏せる（スキル名やパスに禁止語が入ることがある）
    write_text(traces_dir / 'summary.json', privacy.mask(json.dumps(summary, ensure_ascii=False, indent=2)) + '\n')
    # この実行で保守役に渡す「新しい回答」。取り込みに成功したら commit-state が「読んだ」と記録する
    seen = read_answer_ids(raw)
    answered = [q.id for q in wiki.load_questions(cfg.repo) if q.answered and q.id not in seen]
    write_json(traces_dir / 'manifest.json', {'run_id': run_id, 'generated_at': iso_utc(now_utc()),
                                              'answered_question_ids': answered, 'skills': manifest})
    removed = _prune(raw, int(cfg.get('raw_retention_days')), today)
    return {'ok': True, 'run_id': run_id, 'traces': written, 'skills': manifest, 'skipped': skipped,
            'answered_question_ids': answered, 'traces_dir': fwd(traces_dir), 'skills_dir': fwd(skills_dir),
            'removed': removed, 'denylist_loaded': True}
