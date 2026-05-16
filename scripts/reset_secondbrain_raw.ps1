param(
    [string]$RawRoot = "",
    [switch]$MovePdfsToIncoming = $true,
    [switch]$ArchiveProcessedMd = $true,
    [switch]$FixMisplacedScanArtifacts = $true
)

$ErrorActionPreference = "Stop"

if (-not $RawRoot) {
    $vault = $env:SECOND_BRAIN_VAULT_ROOT
    if (-not $vault) {
        throw "Set -RawRoot or SECOND_BRAIN_VAULT_ROOT (vault root, not raw subfolder)"
    }
    $RawRoot = Join-Path $vault.TrimEnd('\', '/') "raw"
}

$incoming = Join-Path $RawRoot "incoming"
$incomingProcessed = Join-Path $incoming "processed"
$processed = Join-Path $RawRoot "processed"
$systemScan = Join-Path $RawRoot "system-scan"
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$archive = Join-Path $processed "archive-reset-$stamp"

function Ensure-Dir([string]$Path) {
    if (-not (Test-Path $Path)) {
        New-Item -ItemType Directory -Path $Path | Out-Null
    }
}

Ensure-Dir $incoming
Ensure-Dir $incomingProcessed
Ensure-Dir $processed
Ensure-Dir $systemScan

if ($MovePdfsToIncoming) {
    $pdfs = Get-ChildItem -Path $incomingProcessed -File -Filter *.pdf -ErrorAction SilentlyContinue
    foreach ($pdf in $pdfs) {
        $target = Join-Path $incoming $pdf.Name
        if (Test-Path $target) {
            $target = Join-Path $incoming ("{0}-restored-{1}{2}" -f $pdf.BaseName, $stamp, $pdf.Extension)
        }
        Move-Item -LiteralPath $pdf.FullName -Destination $target
        Write-Host "PDF -> incoming: $($pdf.Name)"
    }
}

if ($FixMisplacedScanArtifacts) {
    $scanNames = @("scan-checkpoint.json", "scan-summary.json")
    foreach ($name in $scanNames) {
        $wrong = Join-Path $processed $name
        if (Test-Path $wrong) {
            $target = Join-Path $systemScan $name
            if (Test-Path $target) {
                $target = Join-Path $systemScan ("{0}-{1}" -f [System.IO.Path]::GetFileNameWithoutExtension($name), $stamp) + ".json"
            }
            Move-Item -LiteralPath $wrong -Destination $target
            Write-Host "Moved misplaced artifact: $name"
        }
    }
}

if ($ArchiveProcessedMd) {
    Ensure-Dir $archive
    $mdFiles = Get-ChildItem -Path $processed -File -Filter *.md -ErrorAction SilentlyContinue
    foreach ($md in $mdFiles) {
        Move-Item -LiteralPath $md.FullName -Destination (Join-Path $archive $md.Name)
        Write-Host "Archived processed md: $($md.Name)"
    }
}

Write-Host ""
Write-Host "Done."
Write-Host "Drop new large .md files directly into: $RawRoot"
Write-Host "Re-convert PDFs from: $incoming"
Write-Host "Archived old processed markdown in: $archive"
