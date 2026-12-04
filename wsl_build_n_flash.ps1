[CmdletBinding(PositionalBinding = $false)]
param(
    [string]$Password,
    [string]$Fastboot = "fastboot",
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$RemainingArgs = @()
)

$ErrorActionPreference = "Stop"

$hasPassword = $PSBoundParameters.ContainsKey("Password")
for ($i = 0; $i -lt $RemainingArgs.Count; $i++) {
    $arg = $RemainingArgs[$i]
    if ($arg -eq "--password") {
        if ($i + 1 -ge $RemainingArgs.Count) {
            Write-Error "--password requires a value"
            exit 1
        }
        $Password = $RemainingArgs[++$i]
        $hasPassword = $true
    } elseif ($arg.StartsWith("--password=")) {
        $Password = $arg.Substring("--password=".Length)
        $hasPassword = $true
    } elseif ($arg -eq "--fastboot") {
        if ($i + 1 -ge $RemainingArgs.Count) {
            Write-Error "--fastboot requires a value"
            exit 1
        }
        $Fastboot = $RemainingArgs[++$i]
    } elseif ($arg.StartsWith("--fastboot=")) {
        $Fastboot = $arg.Substring("--fastboot=".Length)
    } else {
        Write-Error "Unknown option: $arg (expected --password <pw> and/or --fastboot <path>)"
        exit 1
    }
}

if (Test-Path -LiteralPath $Fastboot -PathType Container) {
    $Fastboot = Join-Path $Fastboot "fastboot.exe"
}
$fastbootCmd = Get-Command $Fastboot -ErrorAction SilentlyContinue
if (-not $fastbootCmd) {
    Write-Error "fastboot executable not found: '$Fastboot' (pass --fastboot <path>)"
    exit 1
}
$fastbootExe = $fastbootCmd.Source

$buildArgs = @()
if ($hasPassword) {
    $buildArgs = @("--password", $Password)
}

$sourceWinDir = (Get-Location).Path
$buildDir = "~/_build_the_mtrx_handset"
$exportDir = "/tmp/postmarketOS-export"

Write-Host "1/3 Syncing '$sourceWinDir' to WSL $buildDir..."
& wsl --cd $sourceWinDir -e sh -ec `
    "mkdir -p $buildDir && rsync -a --delete --exclude=/.local --exclude=/.config --exclude=/.venv --exclude=/activate.sh --exclude=/\*.img ./ $buildDir/"
if ($LASTEXITCODE -ne 0) {
    Write-Error "WSL rsync failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

Write-Host "2/3 Building and exporting images in WSL..."
& wsl -e sh -ec `
    "cd $buildDir && (IFS=; set -f; exec ./3_build.sh `$@) && rm -rf $exportDir && . ./activate.sh && pmbootstrap export $exportDir" `
    _ @buildArgs
if ($LASTEXITCODE -ne 0) {
    Write-Error "WSL build/export failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

Write-Host "3/3 Copying exported images to '$sourceWinDir'..."
& wsl --cd $sourceWinDir -e sh -ec `
    "cp -fL $exportDir/*.img ./"
if ($LASTEXITCODE -ne 0) {
    Write-Error "WSL image copy failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

$bootImg = Join-Path $sourceWinDir "boot.img"
$rootfsImg = Join-Path $sourceWinDir "nokia-argon.img"

foreach ($img in @($bootImg, $rootfsImg)) {
    if (-not (Test-Path -LiteralPath $img)) {
        Write-Error "Expected exported image not found: $img"
        exit 1
    }
}

Write-Host "Flashing boot.img..."
& $fastbootExe flash boot $bootImg
if ($LASTEXITCODE -ne 0) {
    Write-Error "fastboot flash boot failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

Write-Host "Flashing nokia-argon.img..."
& $fastbootExe flash userdata $rootfsImg
if ($LASTEXITCODE -ne 0) {
    Write-Error "fastboot flash userdata failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

Write-Host "Rebooting device..."
& $fastbootExe reboot
if ($LASTEXITCODE -ne 0) {
    Write-Error "fastboot reboot failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}
