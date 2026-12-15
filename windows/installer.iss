; Browser2ONVIF Windows installer (Inno Setup 6). Built by windows\build_win.ps1, which passes:
;   /DAppVersion=2.0.0 /DAppNumericVersion=2.0.0 /DChannel=release|beta|alpha /DSourceDir=dist\Browser2ONVIF
;   /DOutputDir=dist /DOutputBaseName=Browser2ONVIF-2.0.0-Windows-Setup /DIconFile=assets\AppIcon.ico

#ifndef AppVersion
  #define AppVersion "2.0.0"
#endif
#ifndef AppNumericVersion
  #define AppNumericVersion "2.0.0"
#endif
#ifndef Channel
  #define Channel "release"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\Browser2ONVIF"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif
#ifndef OutputBaseName
  #define OutputBaseName "Browser2ONVIF-" + AppVersion + "-Windows-Setup"
#endif
#ifndef IconFile
  #define IconFile "..\assets\AppIcon.ico"
#endif
#ifndef RepoUrl
  #define RepoUrl ""
#endif
#define AppName "Browser2ONVIF"
#define AppExe "Browser2ONVIF.exe"

[Setup]
AppId={{6F1C2B9E-6A55-4B7E-9C0B-2B2F0A6E0B21}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion} ({#Channel})
VersionInfoVersion={#AppNumericVersion}
AppPublisher=Browser2ONVIF
#if RepoUrl != ""
AppPublisherURL={#RepoUrl}
AppSupportURL={#RepoUrl}/issues
#endif
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
OutputDir={#OutputDir}
OutputBaseFilename={#OutputBaseName}
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\{#AppExe}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "runatlogin"; Description: "Open Browser2ONVIF when I sign in to Windows"; GroupDescription: "Startup:"; Flags: unchecked
Name: "firewall"; Description: "Allow Browser2ONVIF through Windows Firewall (ONVIF discovery UDP 3702, ONVIF TCP 8100-8199, RTSP TCP 8600-8699; all network profiles)"; GroupDescription: "Network:"
Name: "runasadmin"; Description: "Always run as administrator (enables dedicated camera IP addresses; UAC asks at each launch)"; GroupDescription: "Network:"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"; IconFilename: "{app}\{#AppExe}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Registry]
; Same value the in-app "Open at login" switch writes (platform_win.RUN_VALUE).
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "{#AppName}"; ValueData: """{app}\{#AppExe}"""; Tasks: runatlogin; Flags: uninsdeletevalue
Root: HKCU; Subkey: "Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers"; ValueType: string; ValueName: "{app}\{#AppExe}"; ValueData: "~ RUNASADMIN"; Tasks: runasadmin; Flags: uninsdeletevalue

[Run]
; Remove any rules from an earlier install first (older builds scoped them to Private/Domain only), so an upgrade
; replaces them instead of adding duplicates. A missing rule just makes netsh exit non-zero, which is ignored.
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Browser2ONVIF"""; Flags: runhidden; Tasks: firewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Browser2ONVIF ONVIF discovery"""; Flags: runhidden; Tasks: firewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Browser2ONVIF ONVIF and RTSP"""; Flags: runhidden; Tasks: firewall
; profile=any: Windows marks new networks Public by default, and Private/Domain-only rules left ONVIF/RTSP blocked
; from the LAN there. The rules stay limited to the app program and its own ports.
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""Browser2ONVIF"" dir=in action=allow program=""{app}\{#AppExe}"" enable=yes profile=any"; Flags: runhidden; Tasks: firewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""Browser2ONVIF ONVIF discovery"" dir=in action=allow protocol=UDP localport=3702 enable=yes profile=any"; Flags: runhidden; Tasks: firewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""Browser2ONVIF ONVIF and RTSP"" dir=in action=allow protocol=TCP localport=8100-8199,8600-8699 enable=yes profile=any"; Flags: runhidden; Tasks: firewall
Filename: "{app}\{#AppExe}"; Description: "Launch {#AppName}"; Flags: nowait postinstall skipifsilent
; Hands-free update (the app passes /SILENT ... /RELAUNCH=1): start the new version again, as the signed-in user.
Filename: "{app}\{#AppExe}"; Flags: nowait runasoriginaluser; Check: ShouldRelaunch

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/IM {#AppExe} /T /F"; Flags: runhidden; RunOnceId: "B2OKill"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Browser2ONVIF"""; Flags: runhidden; RunOnceId: "B2OFw1"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Browser2ONVIF ONVIF discovery"""; Flags: runhidden; RunOnceId: "B2OFw2"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Browser2ONVIF ONVIF and RTSP"""; Flags: runhidden; RunOnceId: "B2OFw3"

[UninstallDelete]
; Settings, Chrome profiles and logs in %LOCALAPPDATA%\Browser2ONVIF are kept so a reinstall keeps the cameras.
Type: filesandordirs; Name: "{app}"

[Code]
// ---- hands-free updates --------------------------------------------------------------------------------------------
// The running app starts this Setup with: /SILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /RELAUNCH=1 /WAITPID=<pid>
// and then shuts itself down (cameras stopped cleanly). Setup waits for that process to exit before touching any files.
function OpenProcess(dwDesiredAccess: Cardinal; bInheritHandle: Integer; dwProcessId: Cardinal): Cardinal;
  external 'OpenProcess@kernel32.dll stdcall';
function WaitForSingleObject(hHandle: Cardinal; dwMilliseconds: Cardinal): Cardinal;
  external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseHandle(hObject: Cardinal): Integer;
  external 'CloseHandle@kernel32.dll stdcall';

function InitializeSetup: Boolean;
var
  WaitPid: Integer;
  Proc: Cardinal;
begin
  WaitPid := StrToIntDef(ExpandConstant('{param:WAITPID|0}'), 0);
  if WaitPid > 0 then
  begin
    Proc := OpenProcess($00100000, 0, WaitPid);   // SYNCHRONIZE
    if Proc <> 0 then
    begin
      WaitForSingleObject(Proc, 30000);            // at most 30 s; CloseApplications handles anything left
      CloseHandle(Proc);
    end;
  end;
  Result := True;
end;

function ShouldRelaunch: Boolean;
begin
  Result := ExpandConstant('{param:RELAUNCH|0}') = '1';
end;
