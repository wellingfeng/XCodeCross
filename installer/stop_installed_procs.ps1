param([Parameter(Mandatory = $true)][string]$Root)
$prefix = [System.IO.Path]::GetFullPath($Root).TrimEnd('\') + '\'
Get-CimInstance Win32_Process | Where-Object {
    $_.ProcessId -ne $PID -and
    $_.ExecutablePath -and
    $_.ExecutablePath.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase) -and
    $_.Name -ne 'uninstall.exe'
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
exit 0
