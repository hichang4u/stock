# 실계좌 봇(D:\Private\stock-real)의 감시와 일일 백업 작업 등록. 사용자가 직접 실행한다(관리자 권한은 필요 없다).
# 문서: docs/REAL_TRANSITION_PLAN_2027.md 5.1절(저장소에 올리지 않은 로컬 문서)
#   .\scripts\register_real_tasks.ps1          등록(같은 이름이면 덮어쓴다)
#   .\scripts\register_real_tasks.ps1 -Remove  삭제
#
# 실거래 관문이 열린 뒤에 등록한다. 그 전에는 main.py가 기동 때 스스로 끝나므로
# 감시 작업이 08:00 ~ 10:00에 1분마다 다시 띄우기만 한다.
param([switch]$Remove)

$ErrorActionPreference = "Stop"
$root = "D:\Private\stock-real"
$watchdogName = "StockBotReal_Watchdog"
$backupName = "StockBotReal_Backup"

if ($Remove) {
    foreach ($name in @($watchdogName, $backupName)) {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false
            Write-Host "삭제: $name"
        }
    }
    return
}

$pyw = Join-Path $root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path -LiteralPath $pyw -PathType Leaf)) {
    throw "실계좌 폴더의 가상환경이 없습니다: $pyw"
}
$role = Get-Content -LiteralPath (Join-Path $root ".stock-role") -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($null -ne $role) { $role = $role.Trim().ToLower() }
if ($role -ne "real") {
    throw "실계좌 폴더의 .stock-role이 real이 아닙니다: $role"
}

$watchdog = Join-Path $root "scripts\watchdog_check.py"
$backup = Join-Path $root "scripts\backup_data.py"

# 모의 봇의 StockBot_Watchdog과 같은 설정이다(1분 간격, 겹치면 건너뜀, 1분 제한).
# Priority를 빼면 기본값 7(낮음)이고, 띄운 봇이 그대로 물려받는다(WATCHDOG_LOW_PRIORITY_FOLLOWUP_20261224).
$watchdogAction = New-ScheduledTaskAction -Execute $pyw -Argument "`"$watchdog`"" -WorkingDirectory $root
$watchdogTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1)
$watchdogSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -Priority 5
Register-ScheduledTask -TaskName $watchdogName -Action $watchdogAction -Trigger $watchdogTrigger `
    -Settings $watchdogSettings -Description "실계좌 봇 main.py 생존 감시" -Force | Out-Null

# 모의 봇의 백업은 15:45 백필 뒤에 돈다. 겹치지 않게 16:40에 둔다.
$days = @("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
$backupAction = New-ScheduledTaskAction -Execute $pyw -Argument "`"$backup`" --skip-if-today" -WorkingDirectory $root
$backupTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At "16:40"
$backupSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
    -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $backupName -Action $backupAction -Trigger $backupTrigger `
    -Settings $backupSettings -Description "실계좌 봇 data 백업(stock_backups_real)" -Force | Out-Null

foreach ($name in @($watchdogName, $backupName)) {
    $info = Get-ScheduledTaskInfo -TaskName $name
    Write-Host "등록: $name, 다음 실행 $($info.NextRunTime)"
}
