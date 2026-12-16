# Registers JarvisPCAgent in Windows Task Scheduler using InteractiveToken (Session 1)
# and stops any headless Session 0 service if present.

$ErrorActionPreference = "SilentlyContinue"
foreach ($svcName in @("JarvisPCAgent", "bro-pc", "JarvisPCWorker")) {
    $svc = Get-Service -Name $svcName
    if ($svc) {
        Stop-Service -Name $svcName -Force
        Set-Service -Name $svcName -StartupType Disabled
        Write-Output "Disabled Windows Service: $svcName"
    }
}

$ErrorActionPreference = "Stop"
$pythonExe = "F:\BRO\jarvis-pc\.venv\Scripts\python.exe"
$scriptPath = "F:\BRO\jarvis-pc\local_pc_agent.py"
$action = New-ScheduledTaskAction -Execute $pythonExe -Argument "`"$scriptPath`" --daemon" -WorkingDirectory "F:\BRO\jarvis-pc"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 0) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName "JarvisPCAgent" -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Write-Output "Registered JarvisPCAgent Task Scheduler job (AtLogOn + InteractiveToken Session 1)."
