<#
.SYNOPSIS
    Build the x64 ModelLedger Windows launcher and set its Medium integrity label.
.DESCRIPTION
    Replaces the project root ModelLedger.exe using the .NET Framework x64 C# compiler
    and embeds the project icon. Applies the integrity label to that file only.
    Reports failure if the current account cannot update the label.
.EXAMPLE
    .\src\build_launcher.ps1
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$compiler = Join-Path $env:SystemRoot 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$icacls = Join-Path $env:SystemRoot 'System32\icacls.exe'
$source = Join-Path $PSScriptRoot 'ModelLedgerLauncher.cs'
$icon = Join-Path $PSScriptRoot 'ui\modelledger.ico'
$launcher = Join-Path $projectRoot 'ModelLedger.exe'

& $compiler /nologo /target:winexe /platform:x64 /optimize+ "/win32icon:$icon" "/out:$launcher" $source
if ($LASTEXITCODE -ne 0) {
    throw "ModelLedger.exe compilation failed (csc exit code $LASTEXITCODE)."
}

try {
    & $icacls $launcher /setintegritylevel Medium
    if ($LASTEXITCODE -ne 0) {
        throw "icacls exit code $LASTEXITCODE."
    }
} catch {
    throw "ModelLedger.exe was compiled, but its Medium integrity label could not be set. Run from an elevated host shell: icacls `"$launcher`" /setintegritylevel Medium. $($_.Exception.Message)"
}

Write-Output "Built $launcher with an explicit Medium integrity label."
