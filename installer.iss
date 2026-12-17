#define MyAppName "AirPrint Bridge"
#ifndef MyAppVersion
  #error "Supply /DMyAppVersion=X.Y.Z (or use build.ps1 -Installer)."
#endif
#ifndef MyAppArchitecture
  #error "Supply /DMyAppArchitecture=arm64 or amd64."
#endif
#ifndef SourceExe
  #define SourceExe "dist\" + MyAppArchitecture + "\AirPrintBridge.exe"
#endif
#define MyAppPublisher "Salman Asmat"
#define MyAppExeName "AirPrintBridge.exe"

[Setup]
AppId={{D370A1A2-5678-4321-ABCD-B1C2A3D4E5F6}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\AirPrintBridge
OutputDir=.\Release
OutputBaseFilename=AirPrintBridge_Setup_v{#MyAppVersion}_{#MyAppArchitecture}
Compression=lzma
SolidCompression=yes
#if MyAppArchitecture == "arm64"
ArchitecturesAllowed=arm64
ArchitecturesInstallIn64BitMode=arm64
#elif MyAppArchitecture == "amd64"
ArchitecturesAllowed=x64compatible and not arm64
ArchitecturesInstallIn64BitMode=x64compatible
#else
  #error "Unsupported architecture: use arm64 or amd64."
#endif
PrivilegesRequired=admin
CloseApplications=no

[Tasks]
Name: "firewall"; Description: "Add Windows Firewall rules for AirPrint / IPP (TCP 631 & UDP 5353)"; GroupDescription: "Network Configuration:"
Name: "startservice"; Description: "Start the AirPrint Bridge service now"; GroupDescription: "Service:"

[Files]
Source: "{#SourceExe}"; DestDir: "{app}"; DestName: "{#MyAppExeName}"; Flags: ignoreversion

[Run]
Filename: "netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AirPrint Bridge - IPP (TCP 631)"""; Flags: runhidden waituntilterminated; Tasks: firewall
Filename: "netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AirPrint Bridge - mDNS (UDP 5353)"""; Flags: runhidden waituntilterminated; Tasks: firewall
Filename: "netsh.exe"; Parameters: "advfirewall firewall add rule name=""AirPrint Bridge - IPP (TCP 631)"" dir=in action=allow protocol=TCP localport=631 remoteip=localsubnet profile=any"; Flags: runhidden waituntilterminated; Tasks: firewall
Filename: "netsh.exe"; Parameters: "advfirewall firewall add rule name=""AirPrint Bridge - mDNS (UDP 5353)"" dir=in action=allow protocol=UDP localport=5353 remoteip=localsubnet profile=any"; Flags: runhidden waituntilterminated; Tasks: firewall

[UninstallRun]
Filename: "netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AirPrint Bridge - IPP (TCP 631)"""; Flags: runhidden waituntilterminated; RunOnceId: "RemoveFirewallIPP"
Filename: "netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AirPrint Bridge - mDNS (UDP 5353)"""; Flags: runhidden waituntilterminated; RunOnceId: "RemoveFirewallMDNS"

[Code]
type
  TServiceStatus = record
    ServiceType, CurrentState, ControlsAccepted, Win32ExitCode,
      ServiceSpecificExitCode, CheckPoint, WaitHint: LongWord;
  end;

function OpenSCManager(MachineName, DatabaseName: String; Access: LongWord): THandle;
  external 'OpenSCManagerW@advapi32.dll stdcall';
function OpenService(Manager: THandle; Name: String; Access: LongWord): THandle;
  external 'OpenServiceW@advapi32.dll stdcall';
function CloseServiceHandle(Handle: THandle): Boolean;
  external 'CloseServiceHandle@advapi32.dll stdcall';
function QueryServiceStatus(Service: THandle; var Status: TServiceStatus): Boolean;
  external 'QueryServiceStatus@advapi32.dll stdcall';
function ControlService(Service: THandle; Control: LongWord; var Status: TServiceStatus): Boolean;
  external 'ControlService@advapi32.dll stdcall';
function DeleteService(Service: THandle): Boolean;
  external 'DeleteService@advapi32.dll stdcall';
function StartService(Service: THandle; Count: LongWord; Arguments: THandle): Boolean;
  external 'StartServiceW@advapi32.dll stdcall';

function OpenBridgeService(Access: LongWord): THandle;
var
  Manager: THandle;
  Error: LongWord;
begin
  Manager := OpenSCManager('', 'ServicesActive', 1);
  if Manager = 0 then RaiseException('Cannot open Windows Service Control Manager.');
  try
    Result := OpenService(Manager, 'AirPrintBridge', Access);
    if Result = 0 then begin
      Error := DLLGetLastError;
      if Error <> 1060 then
        RaiseException(Format('Cannot open AirPrintBridge service (Windows error %d).', [Error]));
    end;
  finally
    CloseServiceHandle(Manager);
  end;
end;

procedure ReadServiceStatus(Service: THandle; var Status: TServiceStatus);
begin
  if not QueryServiceStatus(Service, Status) then
    RaiseException('Cannot query AirPrintBridge service status.');
end;

procedure StopBridgeService(Remove: Boolean);
var
  Service: THandle;
  Status: TServiceStatus;
  Attempt: Integer;
begin
  Service := OpenBridgeService($0004 or $0020 or $10000);
  if Service = 0 then Exit;
  try
    for Attempt := 1 to 600 do begin
      ReadServiceStatus(Service, Status);
      if Status.CurrentState = 1 then Break;
      if (Status.CurrentState = 4) or (Status.CurrentState = 7) then
        if not ControlService(Service, 1, Status) then
          if DLLGetLastError <> 1062 then RaiseException('Cannot stop AirPrintBridge service.');
      Sleep(100);
    end;
    ReadServiceStatus(Service, Status);
    if Status.CurrentState <> 1 then
      RaiseException('AirPrintBridge is still completing a print job. Retry after it stops; it has not been force-killed.');
    if Remove then
      if not DeleteService(Service) then
        RaiseException('Cannot remove AirPrintBridge service.');
  finally
    CloseServiceHandle(Service);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  try
    StopBridgeService(False);
  except
    Result := GetExceptionMessage;
  end;
end;

procedure InstallBridgeService();
var
  Service: THandle;
  Status: TServiceStatus;
  Command: String;
  ResultCode, Attempt: Integer;
begin
  Service := OpenBridgeService($0004);
  Command := 'install';
  if Service <> 0 then begin
    CloseServiceHandle(Service);
    Command := 'update';
  end;
  if not Exec(ExpandConstant('{app}\{#MyAppExeName}'), '--startup auto ' + Command,
      ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    RaiseException('Cannot run the AirPrintBridge service installer.');
  if ResultCode <> 0 then RaiseException('AirPrintBridge service registration failed.');
  Service := OpenBridgeService($0004 or $0010);
  if Service = 0 then RaiseException('AirPrintBridge service was not registered.');
  try
    if not WizardIsTaskSelected('startservice') then Exit;
    if not StartService(Service, 0, 0) then
      if DLLGetLastError <> 1056 then RaiseException('Cannot start AirPrintBridge service.');
    for Attempt := 1 to 300 do begin
      ReadServiceStatus(Service, Status);
      if Status.CurrentState = 4 then Exit;
      if Status.CurrentState = 1 then Break;
      Sleep(100);
    end;
    RaiseException('AirPrintBridge did not start. Check its log, printer selection, and configuration.');
  finally
    CloseServiceHandle(Service);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then InstallBridgeService();
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then StopBridgeService(True);
end;
