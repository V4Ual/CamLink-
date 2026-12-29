; Optional Inno Setup 6 script to wrap dist\CamLink.exe into CamLinkSetup.exe
[Setup]
AppName=CamLink
AppVersion=0.1.0
AppPublisher=CamLink
DefaultDirName={autopf}\CamLink
DefaultGroupName=CamLink
OutputDir=..\dist
OutputBaseFilename=CamLinkSetup
Compression=lzma
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
SetupIconFile=..\assets\camlink.ico
UninstallDisplayIcon={app}\CamLink.exe

[Files]
Source: "..\dist\CamLink.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\virtual-cam\build\camlink_vcam.dll"; DestDir: "{app}"; Flags: ignoreversion regserver

[Icons]
Name: "{group}\CamLink"; Filename: "{app}\CamLink.exe"
Name: "{autodesktop}\CamLink"; Filename: "{app}\CamLink.exe"

[Run]
Filename: "{app}\CamLink.exe"; Description: "Launch CamLink"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "regsvr32.exe"; Parameters: "/s /u ""{app}\camlink_vcam.dll"""; Flags: runhidden
