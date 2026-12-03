# E1 외부 종가매수 목록 재현 수집기 작업 등록 (사용자가 직접 실행한다. 관리자 권한은 필요 없다.)
# 문서: docs/superpowers/specs/2026-11-30-close-buy-echo-collector-design.md
#   .\scripts\register_e1_task.ps1 -Trial   0단계(출처 확인)용. data\close_buy_echo\trial\ 에 쓰고 평가일로 세지 않는다
#   .\scripts\register_e1_task.ps1          본 수집. 0단계 확인이 끝난 뒤 다시 실행해 바꾼다(같은 이름으로 덮어쓴다)
#   .\scripts\register_e1_task.ps1 -Remove  삭제
param([switch]$Trial, [switch]$Remove)

$name = "StockBot_E1_Snapshot"
$root = "D:\Private\stock"
$pyw = Join-Path $root ".venv\Scripts\pythonw.exe"
$script = Join-Path $root "scripts\close_buy_echo.py"

if ($Remove) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Host "삭제: $name"
    }
    return
}

$arg = "`"$script`" snapshot"
if ($Trial) { $arg = "$arg --trial" }
$action = New-ScheduledTaskAction -Execute $pyw -Argument $arg -WorkingDirectory $root
# 14:54: 수집기가 14:54:30까지 기다렸다가 받는다.
# 15:53: 10시 개장일(창이 한 시간 밀림)용. 평일에는 이미 기록이 있어 그냥 끝나고(종료 코드 2),
#        14:54 실행을 놓친 날에는 LATE로 남아 평가에서 빠진다.
$days = @("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
$triggers = @(
    (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At "14:54"),
    (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At "15:53")
)
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -StartWhenAvailable:$false -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 5
Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Settings $settings -Force | Out-Null

$mode = "본 수집"
if ($Trial) { $mode = "0단계 시험(--trial)" }
$info = Get-ScheduledTaskInfo -TaskName $name
Write-Host "등록: $name 평일 14:54 · 15:53, $mode, 다음 실행 $($info.NextRunTime)"
