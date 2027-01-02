#define MyAppName "Lora Main"
#ifndef MyAppVersion
#define MyAppVersion "1.0.0"
#endif
#define MyAppExeName "LoraMain.exe"

[Setup]
AppId={{6E0B7C52-3C0B-4C7E-9D57-2B1F6A7D4E11}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher=Tahsinga
DefaultDirName={localappdata}\Programs\Lora Main
DefaultGroupName={#MyAppName}
OutputDir=..\..\installer-output
OutputBaseFilename=LoraMain-Setup-{#MyAppVersion}
Compression=lzma
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\{#MyAppExeName}

[Files]
Source: "..\publish-{#MyAppVersion}\*"; DestDir: "{app}"; Excludes: "*.pdb"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{userdesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"

; Lora Main turns its own auto-start on when the settings are saved; this only cleans up on uninstall.
[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "Lora Main"; Flags: uninsdeletevalue dontcreatekey

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent
