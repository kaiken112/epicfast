; Inno Setup script: builds epicfast-setup.exe from dist\epicfast. No admin rights, no Python needed.
[Setup]
AppId={{8C1E5F0B-3A7D-4E52-9B64-5E7EC4F57A10}
AppName=epicfast
AppVersion=0.2.0
AppPublisher=EzTechMagik Ltd
DefaultDirName={localappdata}\Programs\epicfast
DefaultGroupName=epicfast
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename=epicfast-setup
SetupIconFile=epicfast\gui\static\epicfast.ico
UninstallDisplayIcon={app}\epicfast.exe
Compression=lzma2
SolidCompression=yes
DisableProgramGroupPage=yes
[Files]
Source: "dist\epicfast\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion
[Icons]
Name: "{autoprograms}\epicfast"; Filename: "{app}\epicfast.exe"
Name: "{autodesktop}\epicfast"; Filename: "{app}\epicfast.exe"
[Run]
Filename: "{app}\epicfast.exe"; Description: "Start epicfast"; Flags: nowait postinstall skipifsilent
Filename: "{app}\epicfast.exe"; Flags: nowait; Check: WizardSilent
