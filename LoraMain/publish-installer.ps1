param([Parameter(Mandatory)][string]$Version)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path "$PSScriptRoot\layout\pos-layout.sql")) {
    throw 'layout\pos-layout.sql is missing. It is the till database layout and is kept out of git.'
}
$iscc = @($env:INNO_SETUP_COMPILER, 'C:\Program Files (x86)\Inno Setup 6\ISCC.exe', "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $iscc) { throw 'Inno Setup 6 was not found.' }
$publish = Join-Path $PSScriptRoot "publish-$Version"
if (Test-Path $publish) { throw "Versioned publish directory already exists: $publish" }
dotnet publish "$PSScriptRoot\LoraMain.csproj" --configuration Release --runtime win-x64 --self-contained true --output $publish /p:PublishSingleFile=true /p:IncludeNativeLibrariesForSelfExtract=true /p:Version=$Version
if ($LASTEXITCODE -ne 0) { throw 'dotnet publish failed.' }
& $iscc "/DMyAppVersion=$Version" "$PSScriptRoot\installer\LoraMain.iss"
if ($LASTEXITCODE -ne 0) { throw 'Inno Setup failed.' }
