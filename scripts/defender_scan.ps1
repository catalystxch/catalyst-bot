# Scan one release file with Microsoft Defender and fail unless it was really scanned.
#
# GitHub's Windows runners exclude whole drives from Defender. MpCmdRun then
# prints "was skipped" but still exits 0, so v1.4.42 was published unscanned and
# Defender blocked it on users' PCs.
param(
    [Parameter(Mandatory = $true)][string]$Path,
    [string]$Scanner = ""
)

$ErrorActionPreference = "Stop"
$file = (Resolve-Path -LiteralPath $Path).ProviderPath

if (-not $Scanner) {
    $candidates = @(
        Get-ChildItem "$env:ProgramData/Microsoft/Windows Defender/Platform" -Directory -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending |
            ForEach-Object { Join-Path $_.FullName "MpCmdRun.exe" }
        Join-Path $env:ProgramFiles "Windows Defender/MpCmdRun.exe"
    )
    $Scanner = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $Scanner) { throw "Defender scan failed: MpCmdRun.exe is unavailable" }

    # Only ever change settings on a throwaway build machine, never on a real PC.
    if ($env:GITHUB_ACTIONS -eq "true" -and $env:RUNNER_ENVIRONMENT -eq "github-hosted") {
        Set-Service WinDefend -StartupType Automatic -ErrorAction SilentlyContinue
        Start-Service WinDefend -ErrorAction SilentlyContinue
        foreach ($kind in "ExclusionPath", "ExclusionExtension", "ExclusionProcess") {
            $values = @((Get-MpPreference).$kind | Where-Object { $_ })
            if ($values.Count) {
                $arguments = @{ $kind = $values }
                Remove-MpPreference @arguments
            }
        }
        Set-MpPreference -DisableArchiveScanning $false -MAPSReporting Advanced -SubmitSamplesConsent NeverSend
        & $Scanner -SignatureUpdate
        if ($LASTEXITCODE -ne 0) { throw "Defender scan failed: definitions could not be updated" }
    }
}

$output = (& $Scanner -Scan -ScanType 3 -File $file -DisableRemediation 2>&1 | Out-String)
$code = $LASTEXITCODE
Write-Host $output
if ($code -ne 0) { throw "Defender scan failed for $file with code $code" }
if ($output -match "skipped") { throw "Defender scan failed: $file was skipped, not scanned" }
if ($output -notmatch "found no threats") { throw "Defender scan failed: no clean result for $file" }
Write-Host "Defender scanned $file and found no threats"
