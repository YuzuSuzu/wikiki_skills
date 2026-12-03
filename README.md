# wikiskill

Claude Code や Codex CLI に入れている「スキル」を、使った記録をもとに少しずつ良くしていくための仕組みです。

- 週に 1 回、利用ログを読んで「スキルがうまく働かなかった場面」「うまく働いた場面」をパターンとして Wiki に貯めます
- 同じ失敗が 3 回以上たまると、スキルの修正案（提案）を作ります
- 提案を採用するかどうかは、あなたが差分を見て決めます。**無人の週次実行がスキル本体を書き換えることはありません**

論文 WikiSkill（[arXiv:2608.27454](https://arxiv.org/abs/2608.27454)）の「ログ → Wiki → スキル」という考え方を、個人の Windows 環境で動くように作り直したものです。

```
利用ログ ──(週次バッチ)──▶ Wiki（パターン）──▶ 提案 ──(あなたが採用)──▶ スキル
~/.claude/projects          wiki/patterns/        proposals/                ~/.claude/skills
~/.codex/sessions                                                           ~/.codex/skills
```

## 必要なもの

| もの | 確かめ方 |
|---|---|
| Windows 10 / 11 | — |
| Git（`user.name` と `user.email` を設定済み） | `git --version` |
| Python 3.10 以上（追加のライブラリは不要） | `python --version` |
| Claude Code か Codex CLI（片方だけでも動きます） | `claude --version` / `codex --version` |

## セットアップ

PowerShell で、上から順に実行します。10 分ほどで終わります。

### 1. 置く

```powershell
git clone https://github.com/YuzuSuzu/wikiki_skills.git C:\work\wikiskill
cd C:\work\wikiskill
```

`C:\work\wikiskill` に置くと、あとの書き換えが要りません。別の場所に置いたときは、`skill/wikiskill/SKILL.md` にある `C:\work\wikiskill`（2 か所）を、置いた場所に書き換えてください。

### 2. 禁止語の一覧を作る

Wiki への記載を禁じる語を、改行で区切って並べるテキストです。**中身が無くても構いませんが、これが見つからないと道具は止まります**（伏せる処理を通さずに進むのを避けるためです）。置き場所は、このフォルダとは別にします。

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.wikiskill-private" | Out-Null
New-Item -ItemType File "$env:USERPROFILE\.wikiskill-private\denylist.txt"
notepad "$env:USERPROFILE\.wikiskill-private\denylist.txt"
```

### 3. 設定を自分の環境に合わせる

`config/wikiskill.json` をエディタで開き、次の 5 か所を確かめます。`~` はあなたのユーザーフォルダ（`C:\Users\<名前>`）を指します。

| 項目 | 書くこと | ふつうの値 |
|---|---|---|
| `hosts` の `enabled` | 使っていないほうを `false` にする。ログのフォルダが無いのに `true` だと止まります | Claude Code だけなら `codex` を `false`、Codex だけなら `claude-code` を `false` |
| `skill_roots` の `claude-user` の `path` | Claude Code のスキルのフォルダ | `"~/.claude/skills"` |
| `skill_roots` の `project` の `glob` | プロジェクトごとのスキルを探す場所。無ければこの 1 項ごと消してよい | `["C:/work/*/.claude/skills"]` |
| `protected_paths` | 無人実行に絶対に触らせないフォルダ | `["~/.claude", "~/.codex", "~/.agents"]` |
| `denylist_path` | 手順 2 で作ったファイル | `"~/.wikiskill-private/denylist.txt"` |

`exclude_cwds` は空（`[]`）でかまいません。ほかの項目は、最初はそのままで動きます。

直した所があれば、コミットします（何も直していなければ、この操作は不要です）。**未コミットの変更が残っていると、週次バッチは安全のために始まりません。**

```powershell
git add config/wikiskill.json
git commit -m "chore: 設定を自分の環境に合わせる"
```

#### Claude Code だけ・Codex だけで使う場合

片方だけの PC でも動きます。違いは次の 3 点です。

- **`hosts` で、入れていないほうの `enabled` を必ず `false` にします。** そのままだと「ログの場所がありません」と表示して止まります
- `skill_roots` と `protected_paths` は、フォルダが無い行が残っていてもかまいません（無い場所は読みとばします）
- 週次バッチの `-Engine auto` は、入っているほうを自動で使います。手順 5 のスキルも、置き場があるほうにだけ入ります

Codex で週次バッチを動かす経路（`codex exec`）は、作者の環境では予行（`-DryRun`）と作り物のエンジンでの試験までの確認です。Codex だけで使うときは、手順 6 の前に 1 回手で実行し、`reports/` のレポートが `status: ok` になることを確かめてください。

#### どちらを使うかは 3 か所で選べます

Codex が必須の処理も、Claude Code が必須の処理もありません。

| 選ぶもの | 選び方 | 既定 |
|---|---|---|
| ログを読む相手 | `config/wikiskill.json` の `hosts` の `enabled` | 両方 |
| 対話用スキルを入れる先（手順 5） | `install-skill.ps1 -Agent claude` / `codex` / `both` | `both` |
| 週次バッチを動かすエンジン（手順 6） | `register-task.ps1 -Engine claude` / `codex` / `auto`（`run-weekly.ps1` も同じ） | `auto` |

`auto` は、設定の `engine_order` の順に試し、動かなければ次のエンジンに切り替えます。片方に固定したいときは `-Engine` で名前を指定します。

### 4. 動くか確かめる

```powershell
# 設定が読めるか（エラーが出たら、どの項目が悪いかが表示されます）
python tools/wikiskill.py status --pretty

# 試験（作り物のログを使います。数分かかります）
python -m unittest discover -s tests

# 週次バッチの予行。LLM は呼ばず、ログを読んで「実行するはずの内容」だけ表示します
powershell -NoProfile -ExecutionPolicy Bypass -File batch/run-weekly.ps1 -Engine auto -DryRun
```

### 5. 対話用のスキルを入れる

「wikiskill の提案を見せて」と頼めるようにする小さなスキル（`SKILL.md` 1 ファイル）を、`~/.claude/skills/wikiskill` と `~/.codex/skills/wikiskill` に写します。

```powershell
# 先に、何をするかだけ見る
powershell -NoProfile -ExecutionPolicy Bypass -File batch/install-skill.ps1 -WhatIf
# 実行（片方だけに入れるなら、末尾に -Agent claude か -Agent codex を付ける）
powershell -NoProfile -ExecutionPolicy Bypass -File batch/install-skill.ps1
```

### 6. 週 1 回の自動実行を登録する

Windows のタスクスケジューラに「WikiSkill Weekly」（毎週月曜 13:30）を登録します。PC が切れていたら、次に起動したときに動きます。

```powershell
# 先に、登録の内容だけ見る
powershell -NoProfile -ExecutionPolicy Bypass -File batch/register-task.ps1 -WhatIf
# 登録（時刻を変えるなら -At '20:00'、エンジンを固定するなら -Engine claude か -Engine codex を付ける）
powershell -NoProfile -ExecutionPolicy Bypass -File batch/register-task.ps1
# やめるとき
powershell -NoProfile -ExecutionPolicy Bypass -File batch/unregister-task.ps1
```

すぐに 1 回動かしたいときは、`-DryRun` を外して実行します。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File batch/run-weekly.ps1 -Engine auto
```

週次バッチは、Claude Code（`claude -p`）か Codex（`codex exec`）を 2 回呼びます。その分、お使いのプランの利用枠を使います。

## ふだんの使い方

週次バッチが終わるとトースト通知が出ます。あとは Claude Code か Codex に、ふつうの言葉で頼みます。

| 頼み方 | 起きること |
|---|---|
| 「wikiskill の状況は」 | 未決の提案、あなたへの質問、前回の実行結果を表示 |
| 「wikiskill の提案を見せて」 | 提案を 1 件ずつ差分つきで表示。「採用」と言ったものだけスキルに反映し、「見送り」は理由を記録 |
| 「さっきの〇〇スキルは失敗だった」「〇〇はうまくいった」 | 次の週次で読まれるメモとして記録 |
| 「wikiskill を今すぐ回して」 | 週次バッチの実行方法を案内 |

採用した変更は、適用前の状態を保存してあるので取り消せます。約 4 週間後に「効いたか」を見直す案内も出ます。

結果を自分で読むなら、週次のレポートは `reports/`、パターンの目録は [wiki/index.md](wiki/index.md)、あなたへの質問は [inbox/questions.md](inbox/questions.md) にあります。

## 困ったとき

| 症状 | 直し方 |
|---|---|
| `設定の誤り（hosts.codex.log.root）` や `（hosts.claude-code.log.root）` と出る | 入れていないエージェントの `enabled` を `false` にする（手順 3） |
| 「禁止語の一覧が読めません」と出る | 手順 2 のファイルがあるか、`denylist_path` が合っているかを確かめる |
| 週次バッチがすぐ終わって何も起きない | `git status` で未コミットの変更が無いか確かめる。原因は `logs/` のログと `reports/` の最新のレポートに書かれます |
| 提案が出ない | 同じ失敗の証拠が 3 件たまるまで提案は作られません。数週間は Wiki が育つのを待ちます |
| 提案が的外れ | 「見送り」にして理由を伝えると、同じ提案は出なくなります |

## 安全のための決まり

- スキル本体を書き換えるのは、あなたが提案を名指しで「採用」「取り消し」と言ったときだけ
- 無人実行の LLM は、切り離した作業フォルダ（`.worktrees/weekly`）の中だけで動き、使える道具は読むだけの 4 本に絞ってあります。機械の検査に全部通ったときだけ、結果を取り込みます
- 生のログはリポジトリに入れません（`raw/` は git 管理外）。Wiki に書く前に、禁止語・メールアドレス・電話番号・キーらしい文字列を検査します
- それでも、**Wiki・提案・レポートにはあなたの作業の様子が残ります。このフォルダを公開の場所に push するときは、中身を確かめてからにしてください**

## 索引

| 知りたいこと | 読むもの |
|---|---|
| 運用ルール・操作・Wiki の書式（正本） | [AGENTS.md](AGENTS.md) |
| 設定（取り込み元、スキルの置き場、上限、エンジン） | [config/wikiskill.json](config/wikiskill.json) |
| 無人実行の指示文 | [prompts/maintainer.md](prompts/maintainer.md)・[prompts/proposer.md](prompts/proposer.md) |
| パターンの目録 | [wiki/index.md](wiki/index.md) |
| 週次の記録・スキル変更の台帳 | [wiki/log.md](wiki/log.md)・[wiki/skill-impact.md](wiki/skill-impact.md) |
| 事故報告・質問 | [inbox/corrections.md](inbox/corrections.md)・[inbox/questions.md](inbox/questions.md) |
| 提案・レポート | `proposals/`・`reports/` |

## 仕組み（週次バッチの流れ）

1. `scan` でログを読み、`sample` で禁止語を伏せた抜粋を `raw/` に作る
2. 作り直した作業ツリー（`.worktrees/weekly`）で、保守役（パターンの記録）→ 提案役（修正案）の順に LLM を動かす。無人の LLM が使える道具は、読むだけの `status`・`review-due`・`lint`・`validate-proposal` の 4 本。エンジンは `claude -p` か `codex exec`
3. 機械の検査（作業ツリーの HEAD が動いていないこと → `guard` → `lint` → `privacy` → レポートの有無 → スキルの置き場が変わっていないこと → 変更の範囲）に通ったときだけ、本体へ fast-forward で取り込む
4. 利用者が対話で提案を確かめ、採用（`apply`）か見送り（`reject`）を決める。採用した変更は約 4 週間後に見直す

Claude Code と Codex 以外のエージェント（`.agents` にログを置くものなど）は、`config/wikiskill.json` の `hosts` に 1 項足すと取り込めます。書き方は [AGENTS.md](AGENTS.md) の「取り込み元（host）とスキルの置き場を増やすとき」にあります。

## 開発

- Python 3.10 の標準ライブラリだけで動く（依存なし）。設定は JSON
- 道具: `python tools/wikiskill.py <サブコマンド>`（出力は JSON。`--pretty` で整形）。一覧は [AGENTS.md](AGENTS.md) の「道具」
- 試験: `python -m unittest discover -s tests -v`（作り物のログ `tests/fixtures/` を使う。本物のログは使わない）
- git 管理外: `raw/`（抜粋・スキルの写し・状態）、`snapshots/`（適用前のスキルの写し）、`logs/`、`.worktrees/`、`test-results/`
- 道具のログは `logs/wikiskill.log`（JSON、日次ローテーション）。保持日数は 環境変数 `LOG_RETENTION_DAYS` → 設定の `log_retention_days` → 3 日 の順
