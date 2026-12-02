# C2 수집기 작업 스케줄러 등록 (사용자가 직접 실행한다. 관리자 권한은 필요 없다.)
# 문서: docs/superpowers/specs/2026-12-02-c2-collector-design.md
# 되돌리기: .\scripts\register_c2_tasks.ps1 -Remove
param([switch]$Remove)

$root = "D:\Private\stock"
$pyw = Join-Path $root ".venv\Scripts\pythonw.exe"
$script = Join-Path $root "scripts\c2_collect.py"
$days = @("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")

# 이름, 시각, 인자 목록(여러 개면 차례로 실행), 놓친 실행을 켜질 때 돌릴지, 실행 한도(분)
$tasks = @(
    @{ Name = "StockBot_C2_Decide";  At = "15:19"; Args = @("decide");               Catchup = $false; Limit = 15 },
    @{ Name = "StockBot_C2_NXT0830"; At = "08:29"; Args = @("nxt --slot 0830");      Catchup = $false; Limit = 10 },
    @{ Name = "StockBot_C2_NXT0849"; At = "08:48"; Args = @("nxt --slot 0849");      Catchup = $false; Limit = 10 },
    @{ Name = "StockBot_C2_Evening"; At = "18:20"; Args = @("capture", "settle");    Catchup = $true;  Limit = 30 }
)

foreach ($t in $tasks) {
    if ($Remove) {
        if (Get-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $t.Name -Confirm:$false
            Write-Host "삭제: $($t.Name)"
        }
        continue
    }
    $actions = @()
    foreach ($a in $t.Args) {
        $actions += New-ScheduledTaskAction -Execute $pyw -Argument "`"$script`" $a" -WorkingDirectory $root
    }
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At $t.At
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes $t.Limit) `
        -StartWhenAvailable:$t.Catchup -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 5
    Register-ScheduledTask -TaskName $t.Name -Action $actions -Trigger $trigger -Settings $settings -Force | Out-Null
    Write-Host "등록: $($t.Name) 평일 $($t.At) -> $($t.Args -join ' 후 ')"
}

if (-not $Remove) {
    Get-ScheduledTask -TaskName "StockBot_C2_*" | ForEach-Object {
        $info = Get-ScheduledTaskInfo -TaskName $_.TaskName
        Write-Host ("{0,-22} {1,-6} 다음 실행 {2}" -f $_.TaskName, $_.State, $info.NextRunTime)
    }
}
