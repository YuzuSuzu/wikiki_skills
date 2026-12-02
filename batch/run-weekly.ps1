# batch/run-weekly.ps1
# wikiskill の週次バッチ。タスクスケジューラ「WikiSkill Weekly」から呼ばれる。
#   -Engine auto|claude|codex  動かすエンジン（auto は設定の engine_order の順に試す）
#   -DryRun                    LLM を呼ばない。scan と sample は実際に行い（raw/ に scan の結果と抜粋を書き、
#                              8 週より古い raw を消す）、そのあと実行するはずのコマンドと権限の指定をログに出して終わる。
#                              作業ツリーの作成・コミット・commit-state・通知は行わない
#   -NoNotify                  トーストを出さない
# 無人の LLM は、毎回作り直す作業ツリー（.worktrees/weekly）の中で動く。機械の検査に通ったときだけ、
# 本体のブランチへ fast-forward で取り込む。スキル本体は書き換えない（前後のハッシュで確かめる）。
param(
    [ValidateSet('auto', 'claude', 'codex')][string]$Engine = 'auto',
    [switch]$DryRun,
    [switch]$NoNotify
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = New-Object System.Text.UTF8Encoding $false
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONDONTWRITEBYTECODE = '1'

$Repo = Split-Path -Parent $PSScriptRoot
# 作業フォルダを本体にそろえる（道具は、作業ツリーの下から呼ばれると無人実行として扱うため）
Set-Location $Repo
$Tool = Join-Path $Repo 'tools\wikiskill.py'
$Raw = Join-Path $Repo 'raw'
$Worktree = Join-Path $Repo '.worktrees\weekly'
$Branch = 'weekly'
$Today = Get-Date -Format 'yyyy-MM-dd'
$LogDir = Join-Path $Repo 'logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir "weekly-$Today.log"
$ReportRel = "reports/$Today-weekly.md"
$Utf8NoBom = New-Object System.Text.UTF8Encoding $false
$Mode = if ($DryRun) { 'dry-run' } else { 'run' }
$GuardedDirs = @('wiki', 'proposals', 'reports', 'inbox')
$RunId = 'none'
$UsedEngine = 'none'
$SwitchNote = ''
$BaseHead = ''
$Merged = $false
# 無人の LLM が使える道具（読むだけの 4 本）。道具の側も、無人実行ではこの 4 本以外を断る
$UnattendedCommands = @('status', 'review-due', 'lint', 'validate-proposal')

function Write-Log([string]$Message) {
    $line = "[$(Get-Date -Format 'HH:mm:ss')] $Message"
    [System.IO.File]::AppendAllText($Log, "$line`r`n", $Utf8NoBom)
    Write-Host $line
}

# ネイティブコマンドを実行する。標準出力と標準エラーを分けて返す（終了コードでは止めない）
function Invoke-Native([string]$Exe, [string[]]$Arguments, [string]$StdinText) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($PSBoundParameters.ContainsKey('StdinText')) {
            # 指示文は標準入力で渡す（PowerShell 5.1 は引数の中の " を正しく渡せないため）
            $all = $StdinText | & $Exe @Arguments 2>&1
        } else {
            $all = & $Exe @Arguments 2>&1
        }
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
    $out = @($all | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] } | ForEach-Object { "$_" }) -join "`n"
    $err = @($all | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] } | ForEach-Object { "$_" }) -join "`n"
    return @{ Code = $code; Out = $out; Err = $err }
}

function Invoke-Git([string]$Dir, [string[]]$Arguments) {
    $r = Invoke-Native 'git' (@('-C', $Dir, '-c', 'core.quotepath=false') + $Arguments)
    Write-Log ("git $($Arguments -join ' ') -> exit $($r.Code)" + $(if ($r.Err) { "`r`n$($r.Err)" } else { '' }))
    return $r
}

# 道具（本体のリポジトリのもの）を実行する。$RepoDir は検査する側のリポジトリ（本体か作業ツリー）
function Invoke-Tool([string]$RepoDir, [string[]]$Arguments, [switch]$Quiet) {
    $r = Invoke-Native 'python' (@($Tool) + $Arguments + @('--repo', $RepoDir, '--raw', $Raw))
    $shown = if ($Quiet -or $r.Out.Length -le 4000) { $r.Out } else { $r.Out.Substring(0, 4000) + ' ...（以下略）' }
    if ($Quiet) { $shown = "（出力 $($r.Out.Length) 字は省略）" }
    Write-Log ("wikiskill $($Arguments -join ' ') -> exit $($r.Code)`r`n$shown" + $(if ($r.Err) { "`r`n$($r.Err)" } else { '' }))
    return $r
}

function ConvertTo-PermPath([string]$Path) {
    # 権限ルールのパスは //c/... の形
    $full = [System.IO.Path]::GetFullPath([Environment]::ExpandEnvironmentVariables(($Path -replace '^~', $env:USERPROFILE)))
    $fwd = ($full -replace '\\', '/').TrimEnd('/')
    return '//' + $fwd.Substring(0, 1).ToLower() + $fwd.Substring(2)
}

# 無人の claude に渡す、許可と拒否のツールの一覧。Edit(path) は Write を含む書き込みすべてに効く
function Get-WeeklyPermissions([object]$Config, [string[]]$SkillRoots) {
    $wt = ConvertTo-PermPath $Worktree
    $rawPerm = ConvertTo-PermPath $Raw
    $main = ConvertTo-PermPath $Repo
    $allowed = @("Read($wt/**)", "Read($rawPerm/**)")
    $allowed += $GuardedDirs | ForEach-Object { "Edit($wt/$_/**)" }
    $allowed += $UnattendedCommands | ForEach-Object { "Bash(python tools/wikiskill.py $($_):*)" }

    $denied = @("Edit($wt/wiki/skill-impact.md)")
    # 作業ツリーの 4 フォルダ以外への書き込み
    $denied += @('tools', 'batch', 'prompts', 'config', 'skill', 'tests', 'docs', '.git') | ForEach-Object { "Edit($wt/$_/**)" }
    $denied += @('AGENTS.md', 'CLAUDE.md', 'README.md', '.gitignore') | ForEach-Object { "Edit($wt/$_)" }
    # 本体のリポジトリ（作業ツリーは本体の下にあるので、フォルダごとに並べる）
    $denied += @('wiki', 'proposals', 'reports', 'inbox', 'tools', 'batch', 'prompts', 'config', 'skill', 'tests',
        'docs', 'raw', 'snapshots', 'logs', '.git') | ForEach-Object { "Edit($main/$_/**)" }
    $denied += "Read($main/logs/**)"
    # scan の結果と状態は、本当のスキル名とパスを持つ（伏せていない）ので読ませない。LLM が読むのは traces と skills だけ
    $denied += @("Read($rawPerm/scan/**)", "Read($rawPerm/state.json)")
    # 秘密ファイルと禁止語の一覧
    $denied += @('Read(//c/**/.env*)', 'Read(//c/**/*.key)', 'Read(//c/**/*.pem)', 'Read(//c/**/*.p12)',
        'Read(//c/**/*.keystore)', 'Read(//c/**/*.jks)', 'Read(//c/**/credentials*)', 'Read(//c/**/auth.json)',
        'Read(//c/**/*service-account*.json)', 'Read(//c/**/google-services.json)')
    $denyDir = if ($env:WIKI_PRIVATE_DIR) { $env:WIKI_PRIVATE_DIR } elseif ($Config.denylist_path) { Split-Path -Parent $Config.denylist_path } else { $null }
    if ($denyDir) {
        $p = ConvertTo-PermPath $denyDir
        $denied += @("Read($p/**)", "Edit($p/**)")
    }
    # エージェントの設定・スキルの置き場・dotfiles
    foreach ($path in @($Config.protected_paths)) {
        if ($path) {
            $p = ConvertTo-PermPath $path
            $denied += @("Read($p/**)", "Edit($p/**)")
        }
    }
    # スキルの置き場は、プロジェクトのもの（project:*）も含めて全部、書き込みを拒否する
    foreach ($path in @($SkillRoots)) {
        if ($path) { $denied += "Edit($(ConvertTo-PermPath $path)/**)" }
    }
    $denied += @('Bash(git:*)', 'Skill', 'Agent', 'WebFetch', 'WebSearch')
    return @{ Allowed = $allowed; Denied = $denied }
}

function Get-EngineArgs([string]$Name, [string]$Role, [object]$Config, [hashtable]$Perm) {
    $e = $Config.engines.$Name
    if ($Name -eq 'claude') {
        $a = @('-p', '--model', "$($e.model)", '--effort', "$($e.effort)", '--permission-mode', 'default')
        if ($e.max_turns) { $a += @('--max-turns', "$($e.max_turns)") }
        return $a + @('--no-session-persistence', '--add-dir', $Raw, '--allowedTools') + $Perm.Allowed + @('--disallowedTools') + $Perm.Denied
    }
    # codex: 書き込みは作業ツリーの中だけ。ネットワークは切る。実行をログに残さない
    $a = @('exec', '-C', $Worktree, '-s', 'workspace-write', '--ephemeral',
        '-c', "model_reasoning_effort=$($e.effort)", '-c', 'sandbox_workspace_write.network_access=false')
    if ($e.model) { $a += @('-m', "$($e.model)") }
    return $a + @('-o', (Join-Path $LogDir "weekly-$Today-codex-$Role-last.txt"), '-')
}

function Get-EngineExe([string]$Name, [object]$Config) {
    $command = if ($Config.engines.$Name.command) { "$($Config.engines.$Name.command)" } else { $Name }
    $found = Get-Command $command -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found) { return $found.Source }
    return $null
}

# 指示文（エンジン共通）の末尾に、この実行の情報を付ける
function Get-Prompt([string]$Role, [string]$Name, [object]$Config) {
    $text = [System.IO.File]::ReadAllText((Join-Path $Repo "prompts\$Role.md"), [System.Text.Encoding]::UTF8)
    $info = @"


## 実行時の情報（バッチが付けたもの）

- 今日の日付: $Today
- run_id: $RunId
- engine: $Name
- 作業フォルダ（作業ツリー）: $Worktree
- raw の場所: $Raw
- 抜粋: $Raw\traces\$RunId\ （最初に manifest.json と summary.json を読む）
- スキルの写し: $Raw\skills\$RunId\
- レポート: $ReportRel （frontmatter の run_id は $RunId、engine は $Name）
- 上限: 提案は最大 $($Config.max_proposals_per_run) 件、質問は最大 3 件。根拠にするパターンの証拠は $($Config.min_evidence_for_proposal) 件以上
- 道具: python tools/wikiskill.py <サブコマンド>（使えるのは status・review-due・lint・validate-proposal の 4 本だけ。raw の場所は環境変数で渡してあり、--repo・--raw・--config は指定できない）
"@
    # 切り替えの記録は保守役の仕事（提案役が書くのは、提案・レポートの「提案」の節・質問だけ）
    if ($SwitchNote -and $Role -eq 'maintainer') { $info += "`n- エンジンの切り替え: $SwitchNote。このことを wiki/log.md の今回の項とレポートの「結果の要約」に 1 行で書くこと" }
    return $text + $info + "`n"
}

function Invoke-Engine([string]$Name, [string]$Role, [string]$Exe, [object]$Config, [hashtable]$Perm) {
    $arguments = Get-EngineArgs $Name $Role $Config $Perm
    $prompt = Get-Prompt $Role $Name $Config
    Write-Log "engine=$Name role=$Role を起動します"
    $env:WIKISKILL_RAW = $Raw
    $env:WIKISKILL_UNATTENDED = '1'
    Push-Location $Worktree
    try {
        $r = Invoke-Native $Exe $arguments -StdinText $prompt
    } finally {
        Pop-Location
        Remove-Item Env:WIKISKILL_UNATTENDED -ErrorAction SilentlyContinue
        Remove-Item Env:WIKISKILL_RAW -ErrorAction SilentlyContinue
    }
    Write-Log "engine=$Name role=$Role exit=$($r.Code)`r`n$($r.Out)`r`n$($r.Err)"
    return $r.Code
}

function New-Worktree {
    if (Test-Path $Worktree) { Invoke-Git $Repo @('worktree', 'remove', '--force', $Worktree) | Out-Null }
    Invoke-Git $Repo @('worktree', 'prune') | Out-Null
    if ((Invoke-Git $Repo @('worktree', 'add', '-B', $Branch, $Worktree, 'HEAD')).Code -ne 0) { throw '作業ツリーを作れませんでした' }
    # 作った時点の HEAD を控える。無人の LLM がコミットすると、未コミットの変更だけを見る検査をすり抜けるため
    $script:BaseHead = (Invoke-Git $Worktree @('rev-parse', 'HEAD')).Out.Trim()
    if ($script:BaseHead -notmatch '^[0-9a-f]{40}$') { throw '作業ツリーの HEAD を読めませんでした' }
}

# 作業ツリーの HEAD とブランチが、作った時点から動いていないことを確かめる
function Assert-WorktreeHead {
    $head = (Invoke-Git $Worktree @('rev-parse', 'HEAD')).Out.Trim()
    $branch = (Invoke-Git $Worktree @('rev-parse', '--abbrev-ref', 'HEAD')).Out.Trim()
    if ($head -ne $script:BaseHead -or $branch -ne $Branch) {
        throw "作業ツリーの HEAD が動いています（無人実行はコミットもブランチの切り替えもしてはいけません。控え $($script:BaseHead.Substring(0, 7)) / 今 $($head.Substring(0, [Math]::Min(7, $head.Length))) $branch）"
    }
}

# 作業ツリーの、控えた HEAD からの変更（追跡ファイルの差分と、未追跡のファイル）の一覧
function Get-WorktreeChanges {
    $tracked = (Invoke-Git $Worktree @('diff', '--name-only', '--no-renames', $script:BaseHead)).Out
    $untracked = (Invoke-Git $Worktree @('ls-files', '--others', '--exclude-standard')).Out
    return @(($tracked + "`n" + $untracked) -split "`n" | ForEach-Object { $_.Trim().Trim('"') } | Where-Object { $_ } | Sort-Object -Unique)
}

function Test-Report([string]$Dir) {
    $path = Join-Path $Dir $ReportRel
    if (-not (Test-Path $path)) { return $false }
    $text = [System.IO.File]::ReadAllText($path, [System.Text.Encoding]::UTF8)
    return $text.StartsWith('---') -and ($text -match "(?m)^run_id:\s*$([regex]::Escape($RunId))\s*$")
}

# 本体のリポジトリにレポートを 1 件書き、指定したファイルだけをコミットする（失敗・対象なしのとき）
function Write-MainReport([string]$Status, [string]$Title, [string[]]$Lines, [string[]]$AlsoCommit) {
    $rel = $ReportRel
    if (Test-Path (Join-Path $Repo $rel)) { $rel = "reports/$Today-weekly-$(Get-Date -Format 'HHmmss').md" }
    $body = "---`nstatus: $Status`nengine: $UsedEngine`nrun_id: $RunId`ndate: $Today`n---`n# $Today 週次（$Title）`n`n## 結果の要約`n"
    $body += (($Lines | ForEach-Object { "- $_" }) -join "`n") + "`n"
    [System.IO.File]::WriteAllText((Join-Path $Repo $rel), $body, $Utf8NoBom)
    $paths = @($rel) + @($AlsoCommit | Where-Object { $_ })
    Invoke-Git $Repo (@('add', '--') + $paths) | Out-Null
    if ((Invoke-Git $Repo (@('commit', '-q', '-m', "chore(wikiskill): weekly $Today ($Status)", '--') + $paths)).Code -ne 0) {
        # コミットできなかった。本体に未コミットの変更を残すと次回から失敗が続くので、書いた分を戻す
        Invoke-Git $Repo (@('reset', '-q', 'HEAD', '--') + $paths) | Out-Null
        Remove-Item (Join-Path $Repo $rel) -Force -ErrorAction SilentlyContinue
        foreach ($other in @($AlsoCommit | Where-Object { $_ })) { Invoke-Git $Repo @('checkout', 'HEAD', '--', $other) | Out-Null }
        throw 'レポートのコミットに失敗しました（書いた分は戻しました）'
    }
    return $rel
}

function Send-Toast([string]$Title, [string]$Body) {
    if ($NoNotify) { Write-Log "通知（-NoNotify のため出さない）: $Title / $Body"; return }
    try {
        [void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
        [void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
        $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
        $t = [System.Security.SecurityElement]::Escape($Title)
        $b = [System.Security.SecurityElement]::Escape($Body)
        $xml.LoadXml("<toast><visual><binding template='ToastGeneric'><text>$t</text><text>$b</text></binding></visual></toast>")
        $toast = New-Object Windows.UI.Notifications.ToastNotification $xml
        # Windows PowerShell 自身のアプリ ID を借りる（追加のモジュールを使わないため）
        $appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
        [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
        Write-Log "通知: $Title / $Body"
    } catch {
        # 通知が出せなくても、全体は失敗にしない
        Write-Log "通知に失敗しました: $($_.Exception.Message)"
    }
}

function Remove-OldLogs([object]$Config) {
    $days = 3
    if ($Config.log_retention_days) { $days = [int]$Config.log_retention_days }
    if ($env:LOG_RETENTION_DAYS -match '^\d+$') { $days = [int]$env:LOG_RETENTION_DAYS }
    Get-ChildItem -Path $LogDir -Filter 'weekly-*' -File -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$days) } |
        ForEach-Object { Remove-Item $_.FullName -Force -ErrorAction SilentlyContinue }
}

# ---------------------------------------------------------------- ここから本体

Write-Log "start mode=$Mode engine=$Engine repo=$Repo"
$Lock = $null
$ExitCode = 0
try {
    # 1. 二重起動を防ぐ（ロックファイルを開いたままにする。異常終了しても OS が手放す）
    try {
        $Lock = [System.IO.File]::Open((Join-Path $LogDir 'weekly.lock'), [System.IO.FileMode]::OpenOrCreate,
            [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    } catch [System.IO.IOException] {
        Write-Log 'すでに実行中です。何もせずに終わります'
        exit 0
    }

    $Config = [System.IO.File]::ReadAllText((Join-Path $Repo 'config\wikiskill.json'), [System.Text.Encoding]::UTF8) | ConvertFrom-Json
    Remove-OldLogs $Config
    $Order = if ($Engine -eq 'auto') { @($Config.engine_order) } else { @($Engine) }
    $UsedEngine = 'none'
    # 同じ日の 2 回目以降は、前のレポートを上書きしないよう時刻付きの別名にする
    if (Test-Path (Join-Path $Repo $ReportRel)) { $ReportRel = "reports/$Today-weekly-$(Get-Date -Format 'HHmmss').md" }

    # 2. 本体の作業ツリーに、追跡ファイルの未コミットの変更があれば止める（fast-forward できなくなるため）
    $dirty = (Invoke-Git $Repo @('status', '--porcelain', '--untracked-files=no')).Out.Trim()
    if ($dirty) {
        if (-not $DryRun) { throw '本体の作業ツリーに未コミットの変更があります。コミットしてからやり直してください' }
        Write-Log '[dry-run] 本体に未コミットの変更があります（本番ならここで失敗として終わります）'
    }

    # 3. スキルの置き場のハッシュ（前）
    $before = Invoke-Tool $Repo @('skills-hash') -Quiet
    if ($before.Code -ne 0) { throw 'skills-hash に失敗しました（設定を確かめてください）' }
    [System.IO.File]::WriteAllText((Join-Path $LogDir "weekly-$Today-skills-before.json"), $before.Out, $Utf8NoBom)
    # 比べるのは guarded_digest（synced など、ハーネス自身が書き換えるフォルダを除いたもの）
    $HashBefore = [regex]::Match($before.Out, '"guarded_digest":\s*"([0-9a-f]+)"').Groups[1].Value
    if (-not $HashBefore) { throw 'skills-hash の結果が読めませんでした' }
    Write-Log "skills-hash（前）: $HashBefore"
    $SkillRoots = @(($before.Out | ConvertFrom-Json).roots | ForEach-Object { $_.path })
    $Perm = Get-WeeklyPermissions $Config $SkillRoots

    # 4. scan → sample
    $scanRun = Invoke-Tool $Repo @('scan')
    if ($scanRun.Code -ne 0) { throw 'scan に失敗しました' }
    $Scan = $scanRun.Out | ConvertFrom-Json
    $RunId = $Scan.run_id
    $sampleRun = Invoke-Tool $Repo @('sample', '--run', $RunId) -Quiet
    if ($sampleRun.Code -ne 0) { throw 'sample に失敗しました' }
    $Sample = $sampleRun.Out | ConvertFrom-Json
    $statusRun = Invoke-Tool $Repo @('status') -Quiet
    if ($statusRun.Code -ne 0) { throw 'status に失敗しました' }
    $Status = $statusRun.Out | ConvertFrom-Json
    $hostLines = @($Scan.hosts.PSObject.Properties | Where-Object { $_.Value.enabled } | ForEach-Object {
            if ($_.Value.error) { "$($_.Name): 読めませんでした" }
            else { "$($_.Name): セッション $($_.Value.sessions) 件・エピソード $($_.Value.episodes) 件（失敗の疑い $($_.Value.suspect.failure)・成功の疑い $($_.Value.suspect.success)・不明 $($_.Value.suspect.unknown)）" }
        })
    Write-Log ("run_id=$RunId 期間=$($Scan.since) 〜 $($Scan.until)`r`n  " + ($hostLines -join "`r`n  "))
    # 読めなかった host は、追記と通知にも出す（commit-state は、読めた host の位置だけを進める）
    $FailedHosts = @($Scan.errors | ForEach-Object { $_.host } | Where-Object { $_ })
    $FailedNote = if ($FailedHosts.Count) { "読めなかった host: $($FailedHosts -join '、')" } else { '' }
    if ($FailedNote) { Write-Log $FailedNote }
    Write-Log "抜粋 $($Sample.traces) 件・未処理の事故報告 $($Status.counts.corrections_open) 件・新しい回答 $($Status.counts.questions_answered_new) 件"
    $HasWork = ($Sample.traces -gt 0) -or ($Status.counts.corrections_open -gt 0) -or ($Status.counts.questions_answered_new -gt 0)

    if ($DryRun) {
        # LLM を呼ばず、実行するはずの内容をログに出して終わる
        if (-not $HasWork) { Write-Log '[dry-run] 対象なし。本番なら LLM を呼ばず、「対象なし」のレポートと log を書いてコミットします' }
        Write-Log "[dry-run] 作業ツリーを作り直す: git worktree remove --force $Worktree; git worktree prune; git worktree add -B $Branch $Worktree HEAD"
        foreach ($name in $Order) {
            $exe = Get-EngineExe $name $Config
            Write-Log "[dry-run] engine=$name 実行ファイル: $(if ($exe) { $exe } else { '見つかりません（本番なら次のエンジンへ切り替えます）' })"
            foreach ($role in @('maintainer', 'proposer')) {
                $a = Get-EngineArgs $name $role $Config $Perm
                $shown = if ($name -eq 'claude') { ($a[0..([array]::IndexOf($a, '--allowedTools') - 1)] -join ' ') + ' --allowedTools <下の許可> --disallowedTools <下の拒否>' } else { $a -join ' ' }
                Write-Log "[dry-run]   $role : $name $shown"
                Write-Log "[dry-run]     作業フォルダ: $Worktree / 指示文: prompts\$role.md + 実行時の情報（標準入力） / 環境変数: WIKISKILL_RAW, WIKISKILL_UNATTENDED=1"
            }
            if ($name -eq 'claude') {
                Write-Log ("[dry-run]   許可（--allowedTools）:`r`n      " + ($Perm.Allowed -join "`r`n      "))
                Write-Log ("[dry-run]   拒否（--disallowedTools）:`r`n      " + ($Perm.Denied -join "`r`n      "))
            }
        }
        Write-Log '[dry-run] 検査: 作業ツリーの HEAD が動いていないか → guard → lint → privacy → レポートの有無 → skills-hash（後）が前と同じか → 控えた HEAD からの変更が wiki/ proposals/ reports/ inbox/ の中だけか'
        Write-Log "[dry-run] 合格なら: git add -A; git commit -m `"chore(wikiskill): weekly $Today (engine=<e>)`"; コミットが 1 件だけかを確かめる; git merge --ff-only $Branch; wikiskill commit-state --run $RunId"
        Write-Log '[dry-run] 通知: 「提案 N 件・質問 N 件・見直し N 件」（失敗のときは「失敗。ログ: <パス>」）'
        Write-Log '[dry-run] 作業ツリーの作成・LLM の起動・コミット・commit-state・通知は行っていません'
        Write-Log 'end (dry-run)'
        exit 0
    }

    if (-not $HasWork) {
        # 対象なし。LLM を呼ばず、レポートと log を書く
        $logPath = Join-Path $Repo 'wiki\log.md'
        $entry = "`n## [$Today] weekly | engine=none`n- 対象なし（抜粋 0 件・未処理の事故報告 0 件・新しい回答 0 件）。LLM は呼んでいない`n- 読んだ期間: $($Scan.since) 〜 $($Scan.until)（run_id=$RunId）`n- " + ($hostLines -join ' / ') + "`n"
        $logText = [System.IO.File]::ReadAllText($logPath, [System.Text.Encoding]::UTF8)
        [System.IO.File]::WriteAllText($logPath, $logText.TrimEnd("`r", "`n") + "`n" + $entry, $Utf8NoBom)
        Write-MainReport 'empty' '対象なし' (@('対象のエピソードが無く、未処理の事故報告も新しい回答も無いため、LLM を呼びませんでした', "読んだ期間: $($Scan.since) 〜 $($Scan.until)") + $hostLines) @('wiki/log.md') | Out-Null
        Send-Toast 'WikiSkill Weekly' ("対象なし。提案 $($Status.counts.proposals_pending) 件・質問 $($Status.counts.questions_open) 件・見直し $($Status.counts.reviews_due) 件" + $(if ($FailedNote) { "。$FailedNote" } else { '' }))
        Write-Log 'end (empty)'
        exit 0
    }

    # 5-6. 作業ツリーを作り直し、エンジンを選んで 保守役 → 提案役 を順に動かす
    $done = $false
    foreach ($name in $Order) {
        $exe = Get-EngineExe $name $Config
        if (-not $exe) {
            Write-Log "engine=$name が見つかりません"
            $SwitchNote = "$name が見つからなかった"
            continue
        }
        New-Worktree
        $UsedEngine = $name
        try {
            $code = Invoke-Engine $name 'maintainer' $exe $Config $Perm
        } catch {
            Write-Log "engine=$name の起動に失敗しました: $($_.Exception.Message)"
            $SwitchNote = "$name の起動に失敗した"
            continue
        }
        # 終了コードでは合否を決めない。レポートを書いたかで決める
        if (-not (Test-Report $Worktree)) {
            Write-Log "engine=$name はレポートを書かずに終わりました（exit $code）"
            $SwitchNote = "$name がレポートを書かずに終わった"
            continue
        }
        try {
            Invoke-Engine $name 'proposer' $exe $Config $Perm | Out-Null
        } catch {
            Write-Log "engine=$name の提案役の起動に失敗しました: $($_.Exception.Message)"
        }
        $done = $true
        break
    }
    if (-not $done) { throw "どのエンジンもレポートを書きませんでした（$SwitchNote）" }
    if ($SwitchNote) { Write-Log "エンジンを切り替えました: $SwitchNote → $UsedEngine" }

    # 7. 機械の検査（LLM の結果に関わらず、本体の道具で作業ツリーを検査する）
    Assert-WorktreeHead
    $guard = Invoke-Tool $Worktree @('guard')
    if ($guard.Code -ne 0) { throw 'guard が不合格です（禁止語の一覧が読めないか、変更を戻せませんでした）' }
    $reverted = @(($guard.Out | ConvertFrom-Json).reverted).Count
    $lint = Invoke-Tool $Worktree @('lint')
    if ($lint.Code -ne 0) { throw "lint が通りませんでした（exit $($lint.Code)）" }
    if ((Invoke-Tool $Worktree @('privacy')).Code -ne 0) { throw 'privacy が通りませんでした（私的情報の検査に当たるファイルがあります）' }
    if (-not (Test-Report $Worktree)) { throw 'レポートがありません（検査で戻された可能性があります）' }
    $after = Invoke-Tool $Repo @('skills-hash') -Quiet
    [System.IO.File]::WriteAllText((Join-Path $LogDir "weekly-$Today-skills-after.json"), $after.Out, $Utf8NoBom)
    $HashAfter = [regex]::Match($after.Out, '"guarded_digest":\s*"([0-9a-f]+)"').Groups[1].Value
    if ($after.Code -ne 0 -or $HashAfter -ne $HashBefore) { throw "スキルの置き場が実行の前後で変わっています（無人実行はスキル本体を書き換えてはいけません。logs の weekly-$Today-skills-before.json と -after.json を比べてください）" }
    # 変更の範囲は、控えた HEAD からの差分と未追跡の両方で見る
    $newProposals = @()
    foreach ($p in (Get-WorktreeChanges)) {
        if ($p -notmatch '^(wiki|proposals|reports|inbox)/' -or $p -eq 'wiki/skill-impact.md') { throw "許されていない場所が書き換えられています: $p" }
        if ($p -match '^proposals/(.+)\.md$') {
            $id = $Matches[1]
            if ((Invoke-Git $Worktree @('cat-file', '-e', "$($script:BaseHead):$p")).Code -ne 0) { $newProposals += $id }
        }
    }
    # 新しい提案を、本物の置き場に対してもう一度検査する。NG のものは取り込まない（提案役は、検査に落ちる提案を
    # 自分では消せない。pending のまま取り込むと、採用できない提案が残る）
    $checkLines = @("guard: 戻したファイル $reverted 件 / lint: OK / privacy: OK / スキルの置き場: 変更なし / 変更の範囲: OK")
    foreach ($id in $newProposals) {
        $v = Invoke-Tool $Worktree @('validate-proposal', $id)
        if ($v.Code -eq 0) {
            $checkLines += "提案 $id の検査（本物の置き場に対して）: OK"
        } else {
            $file = Join-Path $Worktree "proposals\$id.md"
            Invoke-Git $Worktree @('rm', '-q', '--cached', '--ignore-unmatch', '--', "proposals/$id.md") | Out-Null
            Remove-Item $file -Force -ErrorAction SilentlyContinue
            $checkLines += "提案 $id の検査（本物の置き場に対して）: NG。この提案は取り込んでいません（理由はバッチのログ logs/weekly-$Today.log）"
        }
    }
    if ($FailedNote) { $checkLines += "$FailedNote（この host の「どこまで読んだか」は進めていません。次回、同じ期間を読み直します）" }
    if ($SwitchNote) { $checkLines += "エンジンの切り替え: $SwitchNote ため $UsedEngine で実行" }
    $reportPath = Join-Path $Worktree $ReportRel
    $reportText = [System.IO.File]::ReadAllText($reportPath, [System.Text.Encoding]::UTF8)
    $appendix = "`n### 機械の検査（バッチが追記）`n" + (($checkLines | ForEach-Object { "- $_" }) -join "`n") + "`n"
    [System.IO.File]::WriteAllText($reportPath, $reportText.TrimEnd("`r", "`n") + "`n" + $appendix, $Utf8NoBom)

    # 8. コミットして本体へ fast-forward で取り込み、「どこまで読んだか」を進める
    Invoke-Git $Worktree @('add', '-A') | Out-Null
    if ((Invoke-Git $Worktree @('commit', '-q', '-m', "chore(wikiskill): weekly $Today (engine=$UsedEngine)")).Code -ne 0) { throw '作業ツリーのコミットに失敗しました' }
    # 取り込むのは、控えた HEAD の上に積んだ、いまのコミット 1 件だけ
    $count = (Invoke-Git $Repo @('rev-list', '--count', "$($script:BaseHead)..$Branch")).Out.Trim()
    $parent = (Invoke-Git $Repo @('rev-parse', "$Branch^")).Out.Trim()
    if ($count -ne '1' -or $parent -ne $script:BaseHead) { throw "取り込むコミットが 1 件ではありません（$count 件）。無人実行がコミットを作っています" }
    if ((Invoke-Git $Repo @('merge', '--ff-only', $Branch)).Code -ne 0) { throw '本体への取り込み（fast-forward）に失敗しました。本体のブランチが進んでいるか、同じ名前の未追跡ファイルがあります' }
    $Merged = $true
    Write-Log 'merged'
    if ((Invoke-Tool $Repo @('commit-state', '--run', $RunId)).Code -ne 0) { throw 'commit-state に失敗しました' }

    # 9. 通知
    $final = (Invoke-Tool $Repo @('status') -Quiet).Out | ConvertFrom-Json
    Send-Toast 'WikiSkill Weekly' ("提案 $($final.counts.proposals_pending) 件・質問 $($final.counts.questions_open) 件・見直し $($final.counts.reviews_due) 件" + $(if ($FailedNote) { "。$FailedNote" } else { '' }))
} catch {
    # 10. 失敗。本体に status: failed のレポートを 1 件書いてそれだけをコミットする。commit-state は呼ばない
    $reason = $_.Exception.Message
    Write-Log "error: $reason"
    $ExitCode = 1
    if ($DryRun) {
        Write-Log '[dry-run] 本番なら、失敗のレポートを本体に書いてコミットします'
    } else {
        try {
            # 取り込んだあとの失敗（commit-state など）と、取り込む前の失敗とで、文を分ける
            $state = if ($Merged) {
                @('今回の変更は取り込み済みです。そのあとの処理で失敗しました', '「どこまで読んだか」が進んでいないので、次回は同じ期間を読み直します。同じ証拠が重ねて足されていないか、次のレポートで確かめてください')
            } else {
                @('今回の変更は取り込んでいません（作業ツリー .worktrees/weekly に残っています）', '次回は同じ期間を読み直します')
            }
            Write-MainReport 'failed' '失敗' (@("理由: $reason") + $state + @("ログ: logs/weekly-$Today.log")) @() | Out-Null
        } catch {
            Write-Log "error while writing failed report: $($_.Exception.Message)"
        }
        Send-Toast 'WikiSkill Weekly' "失敗。ログ: $Log"
    }
} finally {
    if ($Lock) { $Lock.Close() }
}
Write-Log "end exit=$ExitCode"
exit $ExitCode
