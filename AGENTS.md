# wikiskill の運用ルール（正本）

Claude Code と Codex CLI の利用ログから、スキルがうまく働かなかった場面・うまく働いた場面を週 1 回パターンとして Wiki に貯め、それを根拠にスキルの修正案を出す仕組み。修正を反映するかは利用者が決める。

このファイルが運用ルールの正本で、Claude Code（`CLAUDE.md` 経由）と Codex の両方が読む。

## 絶対の決まり

- スキル本体を書き換えるのは `apply` と `rollback` だけ。どちらも、利用者がその提案を名指しで「採用」「取り消し」と言ったときだけ実行する。まとめての採用を頼まれても、1 件ずつ diff を見せてから
- スキルを書き換えたら、スキルの置き場が git 管理下なら未コミットの変更が出ること、git 管理外ならその旨を利用者に伝える。スキルの置き場のコミットと push はしない
- Wiki・提案・レポート・inbox に私的情報を書かない（人の名前、学校・塾の名前、成績、写真の中身、行き先、記念日、メールアドレス、電話番号、ID、キー、小説や配信の中身）。利用者の発言はそのまま写さず、技術と進捗の言葉に言い換える
- 禁止語の一覧（`denylist_path`）の中身を表示・記録しない。生のログをリポジトリに入れない（`raw/` は git 管理外）
- `wiki/skill-impact.md` は道具だけが追記する。手で書き換えない
- 利用者への質問は 1 回にまとめて聞く
- バッチから無人で起動されたとき（指示文が標準入力で渡されたとき）は、その指示文（`prompts/maintainer.md`・`prompts/proposer.md`）に従う。このファイルの「操作」の節は対話用。無人実行（バッチが `WIKISKILL_UNATTENDED=1` を渡したとき、または道具が `.worktrees/` の下から起動されたとき）に道具が受け付けるのは、読むだけの `status`・`review-due`・`lint`・`validate-proposal` の 4 本だけで、`--repo`・`--raw`・`--config`・`--today` も指定できない

## 用語

- **host**: どのエージェントの記録か。設定（`config/wikiskill.json`）の `hosts` に並べたもの。既定で有効なのは `claude-code` と `codex`
- **target**: どの置き場のどのスキルか。実体のフォルダで識別し、表示は `<scope>:<名前>`（例: `claude-user:context-diet`、`codex-user:context-diet`、`project:myapp:release-check`）。同じ名前でも置き場が別なら別の target。`proposable` の置き場だけが提案の対象で、`observe_only`（プラグイン、`synced/`、`.system/`、`agents-user`）は観察だけ
- **engine**: 週次バッチを動かすもの。`claude` か `codex`

## 構成

| 場所 | 中身 |
|---|---|
| `config/wikiskill.json` | 設定（host、スキルの置き場、上限、エンジン） |
| `tools/wikiskill.py` | 道具の入口。実装は `tools/wikiskill/` |
| `prompts/` | 無人実行の指示文（保守役・提案役。エンジン共通） |
| `batch/` | 週次バッチ、タスクの登録・解除、対話用スキルの導入 |
| `skill/wikiskill/SKILL.md` | 対話用スキル（このファイルを指すだけ） |
| `wiki/` | `index.md`（目録）・`log.md`（週次の記録）・`skill-impact.md`（スキル変更の台帳）・`patterns/`・`archive/` |
| `inbox/` | `corrections.md`（事故報告・満足度）・`questions.md`（利用者への質問と回答） |
| `proposals/` | 提案（状態は frontmatter の `status`） |
| `reports/` | 週次のレポート |
| `raw/`・`snapshots/`・`logs/`・`.worktrees/` | git 管理外。抜粋と状態、適用前のスキルの写し、ログ、無人実行の作業ツリー |

## 道具

`python C:\work\wikiskill\tools\wikiskill.py <サブコマンド>`。どのフォルダからでも呼べる。出力は JSON（`--pretty` で整形）。終了コードは 成功 0 / 検査の不合格 1 / 使い方の誤り 2。

| サブコマンド | すること |
|---|---|
| `status` | 未決の提案、未回答の質問、見直し期限の来た変更、未処理の事故報告、剪定の候補、前回の実行 |
| `validate-proposal <id>` | 提案の形式と、置換の対象が今の本文に 1 か所だけあるかの検査 |
| `apply <id> [--reason <文>]` | スナップショットを取ってスキルに当て、`PURPOSE.md` と台帳を更新する |
| `reject <id> --reason <文>` | 提案を見送り、全内容と理由を台帳に残す |
| `rollback <id> [--force]` | スナップショットからスキルを戻す。適用後に書き換えられていたら差分を示して止まる |
| `review-due` | 見直し期限を過ぎた適用済みの提案と、再発の件数 |
| `record-review <id> --verdict keep\|revise\|revert --note <文>` | 見直しの結果を台帳に追記する（`revert` は rollback も行う） |
| `feedback --host <h> --skill <名前> [--scope <s>] --verdict good\|bad --note <文> [--session <id>]` | 事故報告・満足度を `inbox/corrections.md` に追記する |
| `answer <Q-id> --text <文> [--revise]` | 質問に回答する。`--revise` は、回答済みの質問の回答を置き換える（次の週次で保守役がもう一度読む） |
| `archive <P-id>` | パターンを `wiki/archive/` へ移す |
| `scan`・`sample`・`lint`・`guard`・`privacy`・`commit-state`・`skills-hash` | 週次バッチが使う（`lint` と `privacy` は手でも使える）。`sample` は禁止語の一覧が読めないと抜粋を作らない |

状態を変えるサブコマンド（`feedback`・`answer`・`apply`・`reject`・`rollback`・`record-review`・`archive`）は、変えたファイルだけを 1 コミットにする（`--no-commit` で止められる）。作業ツリーをきれいに保ち、週次の取り込みが止まらないようにするため。

## 操作: review（「wikiskill の提案を見せて」「スキルの提案を確認」）

1. `status` を実行する
2. 未決の提案（`pending_proposals`）を 1 件ずつ示す。`proposals/<id>.md` を読み、対象（target）・host・根拠のパターン・変更内容（diff の形に直して）・期待する効果を見せる。`validate-proposal <id>` の結果も添える
3. 利用者が「採用」と言ったものだけ `apply <id>` を実行する。「見送り」は理由を聞いて `reject <id> --reason <理由>`。決めかねているものは、そのまま残す
4. 採用したら、スキルの置き場に未コミットの変更が出たこと（または git 管理外であること）と、見直しの日（`review_at`）を伝える
5. 未回答の質問（`open_questions`）をまとめて聞き、答えをもらったものを `answer <Q-id> --text <回答>` で記録する（回答を直すときは `--revise`）
6. 見直し期限の来た変更（`review-due`）を、再発の件数と一緒に示す。利用者の判断を聞き、`record-review <id> --verdict keep|revise|revert --note <メモ>` で記録する。`revert` はスキルを戻すので、名指しの指示があったときだけ
7. 剪定の候補（`archive_candidates`: 解決済みで 90 日動きの無いパターン）があれば伝え、了承を得たものを `archive <P-id>` で移す

## 操作: feedback（「さっきの〇〇スキルは失敗だった」「〇〇はうまくいった」）

1. host は今動いているエージェントから決める（Claude Code なら `claude-code`、Codex なら `codex`）。別の host の話なら利用者の言葉に従う
2. `feedback --host <h> --skill <名前> --verdict good|bad --note <何が起きたか>` を実行する。メモは技術と進捗の言葉で 1 行にする（私的情報らしい文字列があると道具が受け付けない）
3. 同じ名前のスキルが複数の置き場にあると、候補が出て止まる。どれの話かを利用者に確かめ、`--scope <scope>` を付けてやり直す
4. 次の週次で保守役が読む、と伝える

## 操作: run（「wikiskill を今すぐ回して」）

- 基本は、バッチを案内する: `powershell -NoProfile -ExecutionPolicy Bypass -File C:\work\wikiskill\batch\run-weekly.ps1 -Engine <エンジン>`。エンジンは、今のエージェントでないほう（Claude Code の対話中なら `codex`、Codex の対話中なら `claude`）か、利用者の指定。`-DryRun` を付けると、LLM を呼ばずに実行するはずの内容を確かめられる（scan と sample は実際に行い、`raw/` に抜粋を書く）
- 対話中のエージェントが自分で保守役・提案役をやる場合は、`scan` → `sample` のあと、`prompts/maintainer.md` と `prompts/proposer.md` に書かれた決まりに従い、最後に同じ検査（`guard` → `lint` → `privacy`）を通す。取り込んだら `commit-state --run <run-id>` を実行する

## 操作: status（「wikiskill の状況は」）

`status` を実行し、未決の提案・未回答の質問・見直し期限の来た変更・未処理の事故報告・前回の実行（日付・エンジン・結果）を短く伝える。

## Wiki の書式

### パターン `wiki/patterns/P-0001-<slug>.md`

```markdown
---
id: P-0001
name: <短い名前>
targets: ["claude-user:context-diet", "codex-user:context-diet"]
hosts: ["claude-code", "codex"]
kind: failure | success
status: active | resolved
first_seen: 2026-12-02
last_seen: 2026-12-02
evidence_count: 3
---
## 現象
## 根本原因
## 証拠
- 2026-12-01 | claude-code | <project> | <session 8 文字> | <何が起きたかを 1 行>
## 対処
```

本文は frontmatter と空行を除いて 10〜30 行。`<slug>` は英小文字・数字・ハイフン。失敗と成功の両方を記録する。同じものは新しく作らず、既存のページの証拠に足す。一般化できる観察だけを書く。

### `wiki/index.md`

`- [P-0001 <名前>](patterns/P-0001-<slug>.md) — <現象・根本原因・対処を 1〜2 文> （claude-code / codex）`

### `wiki/log.md`

`## [YYYY-MM-DD] weekly | engine=<claude|codex>` の見出しと 3〜6 行。追記のみ。対象が無く LLM を呼ばなかった週はバッチが `engine=none` で書く。`archive` は道具が `## [YYYY-MM-DD] archive | P-0001` と 1 行を足す。

### `wiki/skill-impact.md`

道具だけが追記する。1 項 = `## <提案 ID> | <日付> | <applied|rejected|rolled-back|review>` の見出しと、対象・hosts・種類・対象パターン・決定・理由・`review_at`、統合 diff（rejected は提案の全内容）。

### 提案 `proposals/<YYYY-MM-DD>-<scope>-<skill>[-n].md`

frontmatter は `id`・`status`（pending / applied / rejected / rolled-back）・`target`・`hosts`・`target_path`・`action`（create / patch）・`patterns`・`engine`・`created`。節は「根拠」「変更内容」「期待する効果」「見直しのときに見ること」。変更内容は json のコードブロックで、patch は `{"edits": [{"file", "op": "append" | "replace" | "insert_after", "target", "content"}]}`、create は `{"files": {"SKILL.md": "...", "PURPOSE.md": "..."}}`。細かい決まりは `prompts/proposer.md`。

### `PURPOSE.md`（スキルのフォルダに置く。適用のときに道具が書く）

`## Origin`・`## Patterns Addressed`・`## Evolution History`（1 回の変更につき 1 行: 日付、提案 ID、何を変えたか）。

### `inbox/corrections.md` と `inbox/questions.md`

- 事故報告: `- [ ] 2026-12-02 | claude-code | claude-user:context-diet | bad | <メモ> | session=<任意>`。保守役が読んだら `- [x]` にして、末尾に ` → P-0003` を足す
- 質問: `- [ ] Q-0001 | 2026-12-02 | <質問> | 根拠: <episode-id>`。回答されると `- [x]` になり、次の行に `  - 回答 2026-12-03: <文>` が付く

### レポート `reports/YYYY-MM-DD-weekly.md`

frontmatter に `status`（ok / failed / empty）・`engine`・`run_id`。節は 結果の要約 / 見たログ / 新しいパターン / 更新したパターン / 提案 / あなたへの質問 / 見直し期限の来た変更 / 見送ったもの / 検査の結果。

## 取り込み元（host）とスキルの置き場を増やすとき

- host: `config/wikiskill.json` の `hosts` に 1 項足す（`enabled`・`log.type`・`log.root`・`log.glob`）。`log.type` は `claude-code`・`codex`・`notes`（決まった形式を持たないテキストのフォルダ）
- 新しいログの種類: `tools/wikiskill/sources/<type>.py` を 1 つ足し、`tools/wikiskill/sources/__init__.py` の登録表に 1 行足す
- 置き場: `skill_roots` に 1 項足す（`scope`・`path` か `glob`・`mode`・`aliases`）
