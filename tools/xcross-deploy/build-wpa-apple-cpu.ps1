# Build the CPU sampling table for WPT hosts with Performance SDK 1.2.
# The standard Microsoft v1.4.0 plug-in targets 1.3. No system files are changed.
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $AppleSource,
    [Parameter(Mandatory)] [string] $AppleZip,
    [Parameter(Mandatory)] [string] $OutDir,
    [string] $WptDir = (Split-Path -Parent (Get-Command wpaexporter.exe -ErrorAction Stop).Source)
)
$ErrorActionPreference = 'Stop'
$revision = '640b80ae72d4069d4a9ab1c578c5625d508ca342'
$zipDigest = '6502293d20469a8eea87fc5dde11c793f3ffb7d1e05383983908cfa431f6d2f7'
$source = (Resolve-Path -LiteralPath $AppleSource).Path
$zip = (Resolve-Path -LiteralPath $AppleZip).Path
$wpt = (Resolve-Path -LiteralPath $WptDir).Path
$sdk = [Reflection.AssemblyName]::GetAssemblyName((Join-Path $wpt 'Microsoft.Performance.SDK.dll'))
if ($sdk.Version.Major -ne 1 -or $sdk.Version.Minor -ne 2) {
    throw 'This build is only for WPA with Microsoft.Performance.SDK 1.2. Try the official plug-in first.'
}
if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $zipDigest) {
    throw 'Expected Microsoft-Performance-Tools-Apple.zip from v1.4.0.'
}
$compiler = dotnet --list-sdks | ForEach-Object {
    if ($_ -match '^(\d+\.\d+\.\d+)\s+\[(.+)\]$' -and [version]$Matches[1] -ge [version]'8.0') {
        Join-Path $Matches[2] "$($Matches[1])\Roslyn\bincore\csc.dll"
    }
} | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -Last 1
if (-not $compiler) { throw 'Install .NET SDK 8 or later.' }
if (Test-Path -LiteralPath $OutDir) { throw 'Supply a new output directory.' }
$out = (New-Item -ItemType Directory -Path $OutDir).FullName
$dest = (New-Item -ItemType Directory -Path (Join-Path $out 'plugins\InstrumentsProcessor')).FullName
# Read a pinned tree rather than the user's working copy or generated obj files.
$archive = Join-Path $out 'sources.zip'
git -C $source archive --format=zip --output=$archive $revision InstrumentsProcessor LICENSE
if ($LASTEXITCODE -ne 0) { throw 'The source checkout must contain Microsoft v1.4.0.' }
Expand-Archive -LiteralPath $archive -DestinationPath "$out\source"
Expand-Archive -LiteralPath $zip -DestinationPath "$out\release"
$plugin = "$out\release\MicrosoftPerfToolkitAddins\InstrumentsProcessor"
Copy-Item -LiteralPath "$plugin\plist-cil.dll", "$plugin\pluginManifest.json", "$out\source\LICENSE" -Destination $dest

# The newer stack inversion controls require SDK 1.3. Retain the regular stack.
$project = "$out\source\InstrumentsProcessor"
$table = Get-Content -LiteralPath "$project\Tables\CpuSamplingTable.cs" -Raw -Encoding utf8
$table = $table.Replace('using Microsoft.Performance.SDK.Processing.ColumnBuilding;', '')
$table = $table -replace '(?s)private static readonly ColumnVariantProperties .*?(?=public static bool IsDataAvailable)', ''
$table = $table -replace '(?s)AddHierarchicalColumnWithVariants\(stackColumn,.*?(?=tableBuilderWithRowCount.AddColumn\(moduleColumn,)', 'AddHierarchicalColumn(stackColumn, stackProjection, stackAccessProvider); '
if ($table -match 'ColumnVariant|ColumnWithVariants' -or $table -notmatch 'AddHierarchicalColumn\(') {
    throw 'Incompatible CPU table source.'
}
$compat = Join-Path $out 'CpuSamplingTable.compat.cs'
Set-Content -LiteralPath $compat -Value $table -Encoding utf8
$arguments = @('-nostdlib+', '-target:library', '-langversion:10', '-optimize+', '-utf8output',
    "-out:`"$dest\InstrumentsProcessor.dll`"", "-reference:`"$dest\plist-cil.dll`"", "`"$compat`"")
$arguments += Get-ChildItem -LiteralPath $wpt -Filter '*.dll' -File | Where-Object {
    $_.Name -match '^(System(\..*)?|netstandard|mscorlib|Microsoft.Win32.*|Microsoft.CSharp|Microsoft.Performance.SDK)\.dll$' -and
    $_.Name -notmatch 'Native\.dll$'
} | ForEach-Object { "-reference:`"$($_.FullName)`"" }
$arguments += Get-ChildItem -LiteralPath $project -Filter '*.cs' -Recurse -File | Where-Object {
    $_.Name -notlike '*Table.cs'
} | ForEach-Object { "`"$($_.FullName)`"" }
$rsp = Join-Path $out 'build.rsp'
Set-Content -LiteralPath $rsp -Value $arguments -Encoding utf8
dotnet $compiler -noconfig "@$rsp"
if ($LASTEXITCODE -ne 0) { throw 'C# build failed.' }
$plugins = Join-Path $out 'plugins'
$check = & "$wpt\wpaexporter.exe" -nodefault -addsearchdir $plugins -listplugins 2>&1
if ($LASTEXITCODE -ne 0 -or "$check" -notmatch 'iOS Trace Processor') { throw "WPA did not find the plug-in. $check" }
Write-Output $plugins
