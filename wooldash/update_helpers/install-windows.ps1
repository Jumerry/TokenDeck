$ErrorActionPreference = 'Stop'
$target = $update.target
$exe = Join-Path $target 'TokenDeck.exe'
$backup = @{}
$deployed = @()
$stage = $null
$exited = $false
$done = $false

function Open-TokenDeck {
    $launch = @{FilePath = $exe; WorkingDirectory = $target}
    if ($update.browser_mode) { $launch.ArgumentList = '--browser' }
    Start-Process @launch
}

function Move-WithRetry([string]$from, [string]$to) {
    # 旧进程刚退出时文件可能仍被系统短暂占用（杀毒扫描等），重试数次再判定失败。
    for ($i = 0; $i -lt 20; $i++) {
        try {
            Move-Item -LiteralPath $from -Destination $to -ErrorAction Stop
            return
        } catch {
            if ($i -eq 19) { throw }
            Start-Sleep -Milliseconds 300
        }
    }
}

function Write-Result([string]$status, [string]$message = '') {
    $body = @{status = $status; version = $update.version; error = $message} | ConvertTo-Json -Compress
    $temp = $update.result + '.tmp'
    [IO.File]::WriteAllText($temp, $body, [Text.UTF8Encoding]::new($false))
    if ([IO.File]::Exists($update.result)) {
        # PowerShell 会把 $null 转成空字符串，而 File.Replace 不接受空备份路径。
        [IO.File]::Replace($temp, $update.result, [NullString]::Value)
    }
    else { [IO.File]::Move($temp, $update.result) }
}

try {
    [IO.File]::WriteAllText($update.ready, '')
    $parent = Get-Process -Id $update.pid -ErrorAction SilentlyContinue
    if ($parent -and -not $parent.WaitForExit(60000)) { throw '等待 TokenDeck 退出超时' }
    $exited = $true
    if ($update.mode -eq 'windows-setup') {
        $scope = if ($update.all_users) { '/ALLUSERS' } else { '/CURRENTUSER' }
        $parameters = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', '/NOCLOSEAPPLICATIONS', '/NORESTARTAPPLICATIONS', $scope, ('/DIR="' + $target + '"'))
        $process = Start-Process -FilePath $update.asset -ArgumentList $parameters -PassThru -Wait
        if ($process.ExitCode -ne 0) { throw "安装程序退出码 $($process.ExitCode)" }
    } else {
        $stage = Split-Path -LiteralPath $update.asset
        foreach ($name in @('TokenDeck.exe', '_internal')) {
            $live = Join-Path $target $name
            $saved = Join-Path $stage ('previous-' + $name)
            Move-WithRetry $live $saved
            $backup[$live] = $saved
            Move-WithRetry (Join-Path $update.asset $name) $live
            $deployed += $live
        }
    }
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw '安装后找不到 TokenDeck.exe' }
    Write-Result 'installed'
    Open-TokenDeck
    $done = $true
} catch {
    $message = $_.Exception.Message
    foreach ($live in $deployed) {
        try { Remove-Item -LiteralPath $live -Recurse -Force } catch { $message += "; $($_.Exception.Message)" }
    }
    foreach ($live in $backup.Keys) {
        try { Move-WithRetry $backup[$live] $live } catch { $message += "; $($_.Exception.Message)" }
    }
    Write-Result 'error' $message
    if ($exited -and (Test-Path -LiteralPath $exe -PathType Leaf)) { Open-TokenDeck }
    exit 1
} finally {
    if ($done -and $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
}
