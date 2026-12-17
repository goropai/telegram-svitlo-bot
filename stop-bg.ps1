# Stops the bot (both background and windowed instances).
Get-CimInstance Win32_Process |
    Where-Object { $_.CommandLine -match 'bot\.py' -and $_.Name -match '^pythonw?\.exe$' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Host "Stopped PID $($_.ProcessId)" }
