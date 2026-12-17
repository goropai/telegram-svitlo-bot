# Starts the bot in background without a window (if not already running).
$dir = $PSScriptRoot
if (Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'bot\.py' -and $_.Name -match '^pythonw?\.exe$' }) {
    Write-Host "Bot is already running."; exit
}
Start-Process (Get-Command pythonw).Source -ArgumentList "bot.py" -WorkingDirectory $dir -WindowStyle Hidden
Write-Host "Bot started in background. Log: $dir\bot.log"
