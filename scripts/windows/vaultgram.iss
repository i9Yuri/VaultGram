[Setup]
AppId=io.github.i9Yuri.VaultGram
AppName=VaultGram
AppVersion={#Version}
AppPublisher=Yuri Barbosa
DefaultDirName={localappdata}\Programs\VaultGram
DisableDirPage=yes
DefaultGroupName=VaultGram
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
MinVersion=10.0
OutputDir={#OutputDir}
OutputBaseFilename=VaultGram-{#Version}-windows-x64-setup
SetupIconFile={#IconPath}
UninstallDisplayIcon={app}\vaultgram.exe
VersionInfoVersion={#Version}
CloseApplications=yes
RestartApplications=no
Compression=lzma2
SolidCompression=yes

[Languages]
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
Source: "{#Payload}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\VaultGram\VaultGram"; Filename: "{app}\vaultgram.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\VaultGram"; Filename: "{app}\vaultgram.exe"; WorkingDir: "{app}"; Tasks: desktopicon
