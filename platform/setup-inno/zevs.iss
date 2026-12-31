; Zevs setup for Windows, made with Inno Setup. SPDX-License-Identifier: AGPL-3.0-only
; Built by tools/build_setup_inno.py, which gives: Version, Staging (the files of the release ZIP and the four
; scripts of this folder), Parts (the folder of the generated files) and Test.
; This user only, no administrator rights. install.ps1 of the release stays the program that installs.
;
; Zevs-Setup-<version>.exe [/folder="..."] [/update] [/fetched]
;   /update /folder="..."  what "Update Zevs" of the installed version runs, from 1.1.0 on: updates the Zevs in that
;                          folder. ZEVS_UPDATE_AGREED (what it asked about the running strategies) is handed on to
;                          install.ps1 by Windows itself; setup neither reads nor sets it. Every later setup file
;                          has to understand these.
;   /fetched               this file was downloaded as the newest version: setup does not ask zevs.app again.
;
; Without /fetched setup asks https://zevs.app/download/latest.json for the newest version number. Only a higher one
; than its own is used: it downloads zevs-X.Y.Z.zip with its .issig, and installs those files instead of the ones
; inside, after Inno's own signature check, which includes the file name. tests/contract/setup-v1.json says what a
; newer release must keep for this.
;
; Silent: setup copies and checks the files and makes the shortcuts and the entry. Over a Zevs that has running
; containers, or when Docker does not say, nothing changes.
;   /SILENT       (winget's normal way) a person sits there: after a good installation the script of the Zevs icon is
;                 opened without waiting for it (zevs-setup-start.cmd after-setup), with one question first when data
;                 of an earlier Zevs is there, or may be. Not with administrator rights.
;   /VERYSILENT   (winget --silent, automatic runs) no window: the Zevs icon finishes the installation at its first start.
;
; Silent uninstall. /SILENT (winget uninstall, the QuietUninstallString): while Docker has containers of Zevs, running
; or not, or does not say, the same black window as in "Installed apps" asks, and nothing is removed before the answer.
; With /VERYSILENT or /SUPPRESSMSGBOXES nobody is asked: then nothing is removed in that case.

#define Ps "{sys}\WindowsPowerShell\v1.0\powershell.exe"
#define PsArgs "-NoProfile -ExecutionPolicy RemoteSigned -File"

[Setup]
AppId={{6F1C3A52-8E4B-4C7D-9B2A-5A7E0D1C4F90}
AppName=Zevs Strategy Lab and Trader
AppVersion={#Version}
#ifdef Test
AppVerName=Zevs {#Version} (test setup)
VersionInfoDescription=Zevs Setup (test file, not a release)
#else
AppVerName=Zevs {#Version}
VersionInfoDescription=Zevs Setup
#endif
AppPublisher=Zevs (zevs.app)
AppPublisherURL=https://zevs.app
AppSupportURL=https://zevs.app
AppCopyright=Copyright (C) 2026 Zevs (zevs.app). AGPL-3.0-only
VersionInfoVersion={#Version}.0
VersionInfoCompany=Zevs (zevs.app)
VersionInfoProductName=Zevs Strategy Lab and Trader
PrivilegesRequired=lowest
; a 32-bit setup would start the 32-bit PowerShell, which does not find Docker or WSL
SetupArchitecture=x64
; no administrator rights here, and what setup starts (Docker Desktop) would inherit the guard
RedirectionGuard=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
DefaultDirName={code:DefaultFolder}
DisableDirPage=no
; Browse gives the folder that was chosen, nothing is added to it
AppendDefaultDirName=no
; a cancel in the middle of copying would leave a mix of versions, or take earlier shortcuts away
AllowCancelDuringInstall=no
DirExistsWarning=no
DisableProgramGroupPage=yes
InfoBeforeFile={#Parts}\before.txt
WizardStyle=modern dark
SetupIconFile={#Parts}\zevs.ico
WizardSmallImageFile={#Parts}\zevs-small.png
WizardImageFile={#Parts}\wizard.png
UninstallDisplayName=Zevs Strategy Lab and Trader
UninstallDisplayIcon={app}\zevs-setup.ico
CloseApplications=no
SetupMutex=Local\ZevsSetup
SetupLogging=yes
UninstallLogging=yes
Compression=lzma2
; the newest release is a ZIP file
ArchiveExtraction=full
SolidCompression=yes

[ISSigKeys]
; the signature of a downloaded release must be of one of these (main and spare)
Name: "main"; KeyFile: "{#Parts}\setup_public.issigpub"
Name: "spare"; KeyFile: "{#Parts}\setup_public_spare.issigpub"

[Messages]
ConfirmUninstall=Remove %1?%n%nA black window opens and asks whether your data is kept. Nothing is removed before you answer there.
UninstalledAll=%1 was removed.%n%nThe file .env and other files of yours stay in the folder. If you kept your data, keep .env: without it the stored exchange keys cannot be read.
UninstalledMost=%1 was removed, but some of its files or folders are still there.%n%nThe file .env and other files of yours stay too. If you kept your data, keep .env: without it the stored exchange keys cannot be read.

; a copy error cannot be made to leave a mix: after copying, every file is compared (AllCopied)
FileAbortRetryIgnoreSkipNotRecommended=&Skip this file (Zevs is then not installed)

[Tasks]
Name: "desktopicon"; Description: "Put a Zevs icon on the &desktop"

#include AddBackslash(Parts) + "files.iss"

[Icons]
Name: "{userprograms}\Zevs"; Filename: "{app}\zevs-setup-start.cmd"; WorkingDir: "{app}"; IconFilename: "{app}\zevs-setup.ico"; Comment: "Start Zevs"
Name: "{userprograms}\Update Zevs"; Filename: "{#Ps}"; Parameters: "{#PsArgs} ""{app}\update.ps1"""; WorkingDir: "{app}"; IconFilename: "{app}\zevs-setup.ico"; Comment: "Update Zevs"
Name: "{userprograms}\Reset Zevs password"; Filename: "{#Ps}"; Parameters: "{#PsArgs} ""{app}\reset-password.ps1"" -Pause"; WorkingDir: "{app}"; IconFilename: "{app}\zevs-setup.ico"; Comment: "Reset Zevs password"
Name: "{userdesktop}\Zevs"; Filename: "{app}\zevs-setup-start.cmd"; WorkingDir: "{app}"; IconFilename: "{app}\zevs-setup.ico"; Comment: "Start Zevs"; Tasks: desktopicon; Check: DesktopWanted

[Code]
#include AddBackslash(Parts) + "filelist.iss"

const
  Marker = 'zevs-setup.unfinished';
  RemovedNote = 'zevs-setup.removed';
  // zevs-setup-remove.ps1 ends with it when Docker removed Zevs. Not 0: PowerShell ends with 0 after Ctrl+C
  RemovedCode = 10;
  // VERSION as it is unpacked: its own name, because Inno looks for a file to unpack by the name alone
  VersionName = 'zevs-setup.version';
  // how often a file in use is tried again, half a second apart, for all files together
  Tries = 20;
  // the containers of Zevs, as install.ps1 labels them
  OfZevs = ' -q --filter label=com.docker.compose.project=zevs-free';
  FolderNote = 'zevs-install.folder';
  OldEntry = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\Zevs';
  RunOnceKey = 'Software\Microsoft\Windows\CurrentVersion\RunOnce';
  RunName = 'ZevsSetup';
  OwnEntry = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{6F1C3A52-8E4B-4C7D-9B2A-5A7E0D1C4F90}_is1';
  RememberKey = 'Software\Zevs';
  Shop = 'https://zevs.app/download/';
  // in a release: the oldest setup file that can install it
  NeedsName = 'SETUP_MIN';
  NoZevsThere = 'There is no Zevs in this folder, so there is nothing to update. Run the setup file by itself to install Zevs.';
  LinkType = 'Software\Classes\zevs-update';
  RestartAdvice = 'Restart the computer, then double-click';
  NetworkDrive = 4;
  LongestPath = 150;

var
  Outcome: String;   // 'done', 'warning', 'restart' or 'failed'
  What, Fix: String;
  GoesOn: Boolean;
  CloudAccepted, OutsideAccepted: String;
  Updating: Boolean;
  GivenFolder: String;
  // of this run: files are being copied, copying is over, and what the folder was before
  Copying, Copied, WasZevs, WasBegun: Boolean;
  CopyFolder: String;
  // the version that is installed: the one inside this file, or a newer one from zevs.app
  Target: String;
  Newest, Looked, Fetched, Quitting: Boolean;
  DownloadPage: TDownloadWizardPage;

function UseNewest: Boolean;
begin
  Result := Newest;
end;

function UseOwn: Boolean;
begin
  Result := not Newest;
end;

function GetDriveType(Root: String): Cardinal;
  external 'GetDriveTypeW@kernel32.dll stdcall';

function Inside(const Path, Folder: String): Boolean;
var
  Parent: String;
begin
  Result := False;
  if Folder = '' then exit;
  Parent := RemoveBackslash(Folder);
  Result := (CompareText(Path, Parent) = 0) or (Pos(Uppercase(Parent) + '\', Uppercase(Path)) = 1);
end;

function InCloud(const Path: String): Boolean;
begin
  Result := Inside(Path, GetEnv('OneDrive')) or Inside(Path, GetEnv('OneDriveCommercial'))
    or Inside(Path, GetEnv('OneDriveConsumer'));
end;

function FirstLine(const Path: String): String;
var
  Lines: TArrayOfString;
begin
  Result := '';
  if LoadStringsFromFile(Path, Lines) then
    if GetArrayLength(Lines) > 0 then Result := Trim(Lines[0]);
end;

function HoldsZevs(const Folder: String): Boolean;
begin
  Result := FileExists(Folder + '\VERSION') and FileExists(Folder + '\install.ps1')
    and FileExists(Folder + '\docker-compose.yml');
end;

// what a person may carry into a new folder by hand, and what the installer leaves there
function Carried(const Name: String): Boolean;
var
  Names: String;
begin
  Names := '|.env|docker-compose.override.yml|docker-compose.override.yaml|compose.override.yml|'
    + 'compose.override.yaml|zevs-install.log|zevs-install.state|zevs-install.folder|zevs-install.wsl|'
    + 'zevs-update.log|zevs-install.result|desktop.ini|';
  Result := Pos('|' + Lowercase(Name) + '|', Names) > 0;
end;

function OnlyCarried(const Folder: String): Boolean;
var
  Found: TFindRec;
begin
  Result := True;
  if FindFirst(Folder + '\*', Found) then
  try
    repeat
      if (Found.Name <> '.') and (Found.Name <> '..') then
        if (Found.Attributes and FILE_ATTRIBUTE_DIRECTORY <> 0) or not Carried(Found.Name) then
          Result := False;
    until not FindNext(Found);
  finally
    FindClose(Found);
  end;
end;

// the folder that the "Installed apps" entry of an Inno setup, or of the setup before it, names; '' when no Zevs
// is in it any more
function RegisteredFolder(const Entry: String): String;
begin
  Result := '';
  if RegQueryStringValue(HKCU, Entry, 'InstallLocation', Result) then
  begin
    Result := RemoveBackslash(Result);
    if not HoldsZevs(Result) then Result := '';
  end;
end;

// one entry in "Installed apps": a second Zevs is not made while the first one is listed
function Elsewhere(const Folder: String): String;
var
  There: String;
begin
  Result := '';
  There := RegisteredFolder(OwnEntry);
  if (There = '') or (CompareText(There, Folder) = 0) then
  begin
    // the setup before this one: a folder that holds Zevs already may be updated
    There := RegisteredFolder(OldEntry);
    if (There = '') or (CompareText(There, Folder) = 0) or HoldsZevs(Folder) then exit;
  end;
  Result := 'Zevs is already installed in ' + There + '. Choose that folder, or uninstall Zevs in "Installed apps" first.';
end;

// Why Zevs may not go into this folder; empty when it may.
function CheckFolder(const Chosen: String): String;
var
  Folder, Begun, There, Latest: String;
  Zevs: Boolean;
  Mine, Found, Other: Int64;
begin
  Result := '';
  Folder := Trim(Chosen);
  if Folder = '' then Result := 'Choose a folder for Zevs.'
  else if (Pos('\\', Folder) = 1) or (Pos('//', Folder) = 1) then
    Result := 'Zevs cannot be put on a network path. Choose a folder on this computer.'
  else if (Length(Folder) < 3) or (Copy(Folder, 2, 1) <> ':') then
    Result := 'Write the whole path of the folder, starting with the drive letter.';
  if Result <> '' then exit;
  Folder := RemoveBackslash(ExpandFileName(Folder));
  if Length(Folder) <= 3 then
    Result := 'Zevs cannot be put directly on a drive. Choose a folder, for example one named Zevs.'
  else if Inside(Folder, ExpandConstant('{win}')) or Inside(Folder, ExpandConstant('{commonpf32}'))
    or Inside(Folder, ExpandConstant('{commonpf64}')) then
    Result := 'Zevs cannot be put into the Windows or Program Files folder. Choose a folder of your own.'
  else if GetDriveType(Copy(Folder, 1, 3)) = NetworkDrive then
    Result := 'Zevs cannot be put on a network drive. Choose a folder on this computer.'
  else if Length(Folder) > LongestPath then
    Result := 'The path of this folder is too long. Choose a shorter one.'
  else if FileExists(Folder) then
    Result := 'There is a file with this name. Choose another folder.';
  if Result = '' then Result := Elsewhere(Folder);
  if (Result <> '') or not DirExists(Folder) then exit;

  Zevs := HoldsZevs(Folder);
  Begun := FirstLine(Folder + '\' + Marker);
  if not Zevs and (Begun = '') then
  begin
    // after an uninstall by this setup its note says that the folder was Zevs
    if not FileExists(Folder + '\' + RemovedNote) and not OnlyCarried(Folder) then
      Result := 'This folder is not empty and is not a Zevs folder. Choose an empty folder, or add \Zevs to the path.';
    exit;
  end;
  There := FirstLine(Folder + '\VERSION');
  if not StrToVersion(There, Found) then There := '';
  if not StrToVersion(Begun, Other) then Begun := '';
  if (There = '') and (Begun = '') then
  begin
    Result := 'The file VERSION in this folder cannot be read. Choose another folder.';
    exit;
  end;
  Latest := There;
  if (There = '') or ((Begun <> '') and (ComparePackedVersion(Other, Found) > 0)) then
  begin
    Latest := Begun;
    Found := Other;
  end;
  StrToVersion(Target, Mine);
  if ComparePackedVersion(Found, Mine) > 0 then
    Result := 'This folder holds Zevs ' + Latest + ', which is newer than ' + Target + '. Use the newer setup file.';
end;

function DefaultFolder(Param: String): String;
begin
  Result := RegisteredFolder(OldEntry);
  if Result <> '' then exit;
  // after an uninstall: the folder that still holds the person's keys and data is offered again
  if RegQueryStringValue(HKCU, RememberKey, 'Folder', Result) then
    if FileExists(Result + '\' + RemovedNote) then exit;
  Result := GetEnv('USERPROFILE') + '\Zevs';
  if InCloud(Result) then Result := ExpandConstant('{localappdata}\Zevs');
end;

function OutsideProfile(const Folder: String): Boolean;
begin
  Result := not Inside(Folder, GetEnv('USERPROFILE'))
    and (CompareText(FirstLine(Folder + '\' + FolderNote), Folder) <> 0);
end;

// The two questions about a folder, each once; False when the person says no.
function Agreed(const Folder: String): Boolean;
begin
  Result := False;
  if InCloud(Folder) and (CompareText(CloudAccepted, Folder) <> 0) then
  begin
    if SuppressibleMsgBox('This folder is copied to the cloud. The file with your exchange keys would be copied too.'
      + #13#10#13#10 + 'Use it anyway?', mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) <> IDYES then exit;
    CloudAccepted := Folder;
  end;
  if OutsideProfile(Folder) and (CompareText(OutsideAccepted, Folder) <> 0) then
  begin
    if SuppressibleMsgBox('Other people who use this computer can change files in this folder. Your own user folder is safer.'
      + #13#10#13#10 + 'Go on in this folder?', mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) <> IDYES then exit;
    OutsideAccepted := Folder;
  end;
  Result := True;
end;

// ---------------------------------------------------------------- the newest version

// standard base64; anything else in the text is passed over
function Decode64(const Text: String): String;
var
  I, Value, Bits, Count: Integer;
begin
  Result := '';
  Bits := 0;
  Count := 0;
  for I := 1 to Length(Text) do
  begin
    Value := Pos(Copy(Text, I, 1), 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/') - 1;
    if Value < 0 then continue;
    Bits := (Bits shl 6) or Value;
    Count := Count + 6;
    if Count >= 8 then
    begin
      Count := Count - 8;
      Result := Result + Chr((Bits shr Count) and 255);
      Bits := Bits and ((1 shl Count) - 1);
    end;
  end;
end;

// the text of the first "Name": "..." of a piece of JSON, or ''
function Quoted(const Json, Name: String): String;
var
  Rest: String;
  At: Integer;
begin
  Result := '';
  At := Pos('"' + Name + '"', Json);
  if At = 0 then exit;
  Rest := Trim(Copy(Json, At + Length(Name) + 2, Length(Json)));
  if Copy(Rest, 1, 1) <> ':' then exit;
  Rest := Trim(Copy(Rest, 2, Length(Rest)));
  if Copy(Rest, 1, 1) <> '"' then exit;
  Rest := Copy(Rest, 2, Length(Rest));
  At := Pos('"', Rest);
  if At > 0 then Result := Copy(Rest, 1, At - 1);
end;

// three numbers with dots, or ''
function PlainVersion(const Text: String): String;
var
  I, Dots: Integer;
  Number: Int64;
begin
  Result := '';
  Dots := 0;
  for I := 1 to Length(Text) do
    if Text[I] = '.' then Dots := Dots + 1
    else if (Text[I] < '0') or (Text[I] > '9') then exit;
  if (Dots = 2) and StrToVersion(Text, Number) then Result := Text;
end;

function Newer(const Version, Than: String): Boolean;
var
  One, Other: Int64;
begin
  Result := StrToVersion(Version, One) and StrToVersion(Than, Other) and (ComparePackedVersion(One, Other) > 0);
end;

// The number in latest.json. It is taken on trust only for the name of the file to ask for: the signature of
// that file covers its name, and only a higher version than this one is asked for.
function NewestNumber: String;
var
  Body: AnsiString;
  Json: String;
  At: Integer;
begin
  Result := '';
  if not LoadStringFromFile(ExpandConstant('{tmp}\latest.json'), Body) then exit;
  if Length(Body) > 65536 then exit;
  Json := String(Body);
  At := Pos('"zip"', Json);
  if At = 0 then exit;
  Result := PlainVersion(Quoted(Decode64(Quoted(Copy(Json, At, Length(Json)), 'manifest')), 'version'));
end;

// one download with its bar; a signed one is refused unless its .issig is right
function Download(const Url, Name: String; const Signed: Boolean): Boolean;
begin
  Result := False;
  DownloadPage.Clear;
  if Signed then DownloadPage.AddWithISSigVerify(Url, '', Name, nil)
  else DownloadPage.Add(Url, Name, '');
  DownloadPage.Show;
  try
    try
      DownloadPage.Download;
      Result := True;
    except
      Log('Not downloaded: ' + Url + ': ' + GetExceptionMessage);
    end;
  finally
    DownloadPage.Hide;
  end;
end;

// Unpacks the downloaded release, its signature checked once more on the file that stays open. '' when it is good.
function Unpack(const Name, Version: String): String;
var
  Held: TFileStream;
  Folder: String;
begin
  Result := 'The download of Zevs ' + Version + ' could not be checked and unpacked.';
  Folder := ExpandConstant('{tmp}\newest');
  try
    Held := ISSigVerify(nil, ExpandConstant('{tmp}\') + Name, True, True);
    try
      ExtractArchive(ExpandConstant('{tmp}\') + Name, Folder, '', True, nil);
    finally
      Held.Free;
    end;
  except
    Log('Not unpacked: ' + GetExceptionMessage);
    exit;
  end;
  if HoldsZevs(Folder) and (FirstLine(Folder + '\VERSION') = Version) and not FileExists(Folder + '\.env') then
    Result := '';
end;

// Once. False when nothing is to be installed by this file.
function GetNewest: Boolean;
var
  Version, Name, Problem, Needs: String;
  Choices: TArrayOfString;
begin
  Result := True;
  if Looked then exit;
  if Fetched then
  begin
    Looked := True;
    exit;
  end;
  Problem := '';
  if not Download(Shop + 'latest.json', 'latest.json', False) then
    Problem := 'Setup could not get the newest version from zevs.app.'
  else
  begin
    Version := NewestNumber;
    if Version = '' then Problem := 'Setup could not read the answer of zevs.app about the newest version.'
    else if Newer(Version, '{#Version}') then
    begin
      Name := 'zevs-' + Version + '.zip';
      if not Download(Shop + Version + '/' + Name, Name, True) then
        Problem := 'Zevs ' + Version + ' was not downloaded, or its signature is not right, so it is not used.'
      else
        Problem := Unpack(Name, Version);
      if Problem = '' then
      begin
        Needs := PlainVersion(FirstLine(ExpandConstant('{tmp}\newest\') + NeedsName));
        if Newer(Needs, '{#Version}') then
        begin
          SuppressibleMsgBox('Zevs ' + Version + ' needs a newer setup file, so nothing was installed. Get it at '
            + Shop + Version + '/Zevs-Setup-' + Version + '.exe', mbInformation, MB_OK, IDOK);
          Result := False;
          exit;
        end;
        Target := Version;
        Newest := True;
      end;
    end;
  end;
  // a silent run is not asked and installs nothing
  if Problem <> '' then
  begin
    Choices := ['Install the version inside this file', 'Cancel'];
    Result := SuppressibleTaskDialogMsgBox(Problem, 'This setup file holds Zevs {#Version}.', mbError, MB_OKCANCEL,
      Choices, 0, IDCANCEL) = IDOK;
  end;
  Looked := Result;
end;

procedure CancelButtonClick(CurPageID: Integer; var Cancel, Confirm: Boolean);
begin
  if Quitting then Confirm := False;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Reason: String;
begin
  Result := True;
  // before anything is asked about folders; an update skips the first page and comes here from the last one
  if (CurPageID = wpInfoBefore) or (CurPageID = wpReady) then
  begin
    Result := GetNewest;
    if not Result then
    begin
      Quitting := True;
      WizardForm.Close;
    end;
    exit;
  end;
  if CurPageID <> wpSelectDir then exit;
  Reason := CheckFolder(WizardDirValue);
  if Reason <> '' then
  begin
    SuppressibleMsgBox(Reason, mbError, MB_OK, IDOK);
    Result := False;
    exit;
  end;
  Result := Agreed(RemoveBackslash(ExpandFileName(WizardDirValue)));
end;

function HasSwitch(const Name: String): Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), Name) = 0 then Result := True;
end;

function InitializeSetup: Boolean;
begin
  Result := True;
  Updating := HasSwitch('/update');
  Fetched := HasSwitch('/fetched');
  Target := '{#Version}';
  // "C:\x\" arrives with a quote at its end
  GivenFolder := ExpandConstant('{param:folder|}');
  StringChangeEx(GivenFolder, '"', '', True);
  if GivenFolder <> '' then GivenFolder := RemoveBackslash(GivenFolder);
  // an update says which Zevs it means
  if Updating and ((GivenFolder = '') or not HoldsZevs(GivenFolder)) then
  begin
    SuppressibleMsgBox(NoZevsThere, mbError, MB_OK, IDOK);
    Result := False;
  end;
end;

procedure InitializeWizard;
begin
  if GivenFolder <> '' then WizardForm.DirEdit.Text := GivenFolder;
  DownloadPage := CreateDownloadPage('Newest version', 'Setup asks zevs.app for the newest version of Zevs.', nil);
  DownloadPage.ShowBaseNameInsteadOfUrl := True;
end;

// An update keeps the folder and the icons, and has nothing to explain: only the last page before installing
// stays. Inno shows that one in any case when it is the first.
function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := Updating and ((PageID = wpInfoBefore) or (PageID = wpSelectDir) or (PageID = wpSelectTasks));
end;

function UpdateReadyMemo(Space, NewLine, MemoUserInfoInfo, MemoDirInfo, MemoTypeInfo, MemoComponentsInfo,
  MemoGroupInfo, MemoTasksInfo: String): String;
begin
  if Updating then
    Result := 'Zevs in this folder is updated to version ' + Target + ':' + NewLine + Space + GivenFolder
  else
    Result := MemoDirInfo + NewLine + NewLine + MemoTasksInfo;
end;

// an icon the person did not have is not made again by an update
function DesktopWanted: Boolean;
begin
  Result := not Updating or FileExists(ExpandConstant('{userdesktop}\Zevs.lnk'));
end;

// an entry of a list of files is the SHA-256 (64 letters) and the name below the folder
function NameOf(const Entry: String): String;
begin
  Result := Copy(Entry, 65, Length(Entry));
end;

procedure AddFound(List: TStringList; const Root, Below: String);
var
  Found: TFindRec;
begin
  if FindFirst(Root + '\' + Below + '*', Found) then
  try
    repeat
      if (Found.Name = '.') or (Found.Name = '..') then continue;
      if Found.Attributes and FILE_ATTRIBUTE_DIRECTORY <> 0 then
        AddFound(List, Root, Below + Found.Name + '\')
      else
        List.Add(GetSHA256OfFile(Root + '\' + Below + Found.Name) + Below + Found.Name);
    until not FindNext(Found);
  finally
    FindClose(Found);
  end;
end;

// the files of the version that is installed, and the scripts of setup
procedure Listing(List: TStringList);
begin
  if Newest then AddFound(List, ExpandConstant('{tmp}\newest'), '')
  else AddReleaseFiles(List);
  AddOwnFiles(List);
end;

// whether the file is there with exactly this SHA-256
function SameAs(const Path, Sum: String): Boolean;
begin
  try
    Result := CompareText(GetSHA256OfFile(Path), Sum) = 0;
  except
    Result := False;
  end;
end;

// whether nobody has the file open
function Free(const Path: String): Boolean;
var
  Stream: TFileStream;
begin
  try
    Stream := TFileStream.Create(Path, fmOpenReadWrite or fmShareExclusive);
    Stream.Free;
    Result := True;
  except
    Result := False;
  end;
end;

// docker.exe as Find-Docker of install.ps1 finds it: the search path, then the two folders of Docker Desktop
function DockerExe: String;
var
  List, Folder: String;
  At: Integer;
begin
  Result := '';
  List := GetEnv('PATH') + ';' + ExpandConstant('{commonpf64}') + '\Docker\Docker\resources\bin;'
    + ExpandConstant('{localappdata}') + '\Programs\DockerDesktop\resources\bin';
  while (Result = '') and (List <> '') do
  begin
    At := Pos(';', List);
    if At = 0 then At := Length(List) + 1;
    Folder := RemoveQuotes(Trim(Copy(List, 1, At - 1)));
    Delete(List, 1, At);
    // whole paths only: nothing is taken from the folder setup was started in
    if (Copy(Folder, 2, 2) = ':\') and FileExists(AddBackslash(Folder) + 'docker.exe') then
      Result := AddBackslash(Folder) + 'docker.exe';
  end;
end;

// What Docker has of Zevs, for a run without a person: '' nothing, or no Docker here; 'there' containers
// (with Stopped also those that do not run); 'unknown' Docker did not say.
function InDocker(const Stopped: Boolean): String;
var
  Docker, Command: String;
  Code, I: Integer;
  Output: TExecOutput;
begin
  Result := '';
  Docker := DockerExe;
  if Docker = '' then exit;
  Command := 'ps' + OfZevs;
  if Stopped then Command := 'ps -a' + OfZevs;
  Result := 'unknown';
  try
    if not ExecAndCaptureOutput(Docker, Command, ExpandConstant('{sys}'), SW_SHOWNORMAL, ewWaitUntilTerminated,
      Code, Output) then exit;
  except
    Log('Docker could not be asked: ' + GetExceptionMessage);
    exit;
  end;
  if (Code <> 0) or Output.Error then exit;
  Result := '';
  for I := 0 to GetArrayLength(Output.StdOut) - 1 do
    if Trim(Output.StdOut[I]) <> '' then Result := 'there';
end;

// Every file as it was downloaded or is in this setup file, and only then VERSION: a skipped file leaves no new version behind.
// Returns the first name that is not right, or ''.
function AllCopied(const Folder: String): String;
var
  Files: TStringList;
  Path, Expected: String;
  I: Integer;
begin
  Result := '';
  Expected := '';
  Files := TStringList.Create;
  try
    Listing(Files);
    for I := 0 to Files.Count - 1 do
    begin
      if NameOf(Files[I]) = 'VERSION' then
      begin
        Expected := Copy(Files[I], 1, 64);
        continue;
      end;
      Path := Folder + '\' + NameOf(Files[I]);
      if not SameAs(Path, Copy(Files[I], 1, 64)) then
      begin
        Result := NameOf(Files[I]);
        exit;
      end;
    end;
  finally
    Files.Free;
  end;
  if Newest then Path := ExpandConstant('{tmp}\newest\VERSION')
  else
  begin
    ExtractTemporaryFile(VersionName);
    Path := ExpandConstant('{tmp}\') + VersionName;
  end;
  if not CopyFile(Path, Folder + '\VERSION', False) or not SameAs(Folder + '\VERSION', Expected) then
    Result := 'VERSION';
end;

// Before anything is written: the folder again, and every file that will be replaced must be free.
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Folder, Path, Found: String;
  Files: TStringList;
  I, Waited: Integer;
begin
  Folder := RemoveBackslash(ExpandConstant('{app}'));
  Result := CheckFolder(Folder);
  // a silent run was asked nothing: it is refused what a person would have had to agree to
  if (Result = '') and InCloud(Folder) and (CompareText(CloudAccepted, Folder) <> 0) and WizardSilent then
    Result := 'This folder is copied to the cloud, with your keys. Choose another folder.';
  if (Result = '') and OutsideProfile(Folder) and (CompareText(OutsideAccepted, Folder) <> 0) and WizardSilent then
    Result := 'Nothing was installed. Choose a folder in your own user folder.';
  // an update skips the folder page, so the questions are asked here
  if (Result = '') and not WizardSilent and not Agreed(Folder) then
    Result := 'Nothing was installed, as you chose.';
  if Result <> '' then exit;
  // silent over a Zevs, before anything is written: nobody can be asked, so a Zevs that runs is left as it is
  if WizardSilent and (HoldsZevs(Folder) or FileExists(Folder + '\' + Marker)) then
  begin
    Found := InDocker(False);
    if Found = 'there' then
      Result := 'Zevs runs in Docker, so this silent setup changed nothing. Use "Update Zevs" in the Start menu, or run the setup file by itself.'
    else if Found = 'unknown' then
      Result := 'Docker did not say whether Zevs runs, so this silent setup changed nothing. Start Docker Desktop, or run the setup file by itself.';
    if Result <> '' then exit;
  end;
  Files := TStringList.Create;
  try
    Listing(Files);
    Waited := 0;
    for I := 0 to Files.Count - 1 do
    begin
      Path := Folder + '\' + NameOf(Files[I]);
      if DirExists(Path) then
      begin
        Result := 'There is a folder where a file of Zevs belongs: ' + NameOf(Files[I]);
        exit;
      end;
      // a virus scanner holds a file for a moment only, so it is tried again; an equal file is left alone
      while FileExists(Path) and not SameAs(Path, Copy(Files[I], 1, 64)) and not Free(Path) do
      begin
        if Waited >= Tries then
        begin
          Result := 'The file ' + NameOf(Files[I]) + ' is in use or protected. Close the black windows of Zevs and programs that have it open, then try again.';
          exit;
        end;
        Sleep(500);
        Waited := Waited + 1;
      end;
    end;
  finally
    Files.Free;
  end;
end;

// The setup before this one: its own "Installed apps" entry, link type, restart entry and helper, only if they
// point to this folder.
procedure TakeOver(const Folder: String);
var
  Value, Desktop: String;
begin
  if RegQueryStringValue(HKCU, OldEntry, 'InstallLocation', Value)
    and (CompareText(RemoveBackslash(Value), Folder) = 0) then
  begin
    // the Start menu names are the same, so those shortcuts are new ones now; a desktop icon that was not asked
    // for again goes
    if not WizardIsTaskSelected('desktopicon') and RegQueryStringValue(HKCU, OldEntry, 'ZevsDesktop', Desktop)
      and (CompareText(ExtractFileName(Desktop), 'Zevs.lnk') = 0) then DeleteFile(Desktop);
    RegDeleteKeyIncludingSubkeys(HKCU, OldEntry);
    DeleteFile(Folder + '\zevs-setup-uninstall.ps1');
    Log('Took over from the earlier setup.');
  end;
end;

procedure RemoveLeftovers(const Folder: String);
var
  Value: String;
begin
  if RegQueryStringValue(HKCU, LinkType + '\shell\open\command', '', Value)
    and (Pos(Uppercase('"' + Folder + '\update.ps1"'), Uppercase(Value)) > 0) then
    RegDeleteKeyIncludingSubkeys(HKCU, LinkType);
  if RegQueryStringValue(HKCU, RunOnceKey, RunName, Value)
    and ((Pos(Uppercase('"' + Folder + '\Install Zevs.cmd"'), Uppercase(Value)) > 0)
      or (Pos(Uppercase('"' + Folder + '\zevs-setup-run.cmd"'), Uppercase(Value)) > 0)) then
    RegDeleteValue(HKCU, RunOnceKey, RunName);
end;

function LogLines(const Folder: String; var Lines: TArrayOfString): Integer;
begin
  if not LoadStringsFromFile(Folder + '\zevs-install.log', Lines) then SetArrayLength(Lines, 0);
  Result := GetArrayLength(Lines);
end;

function After(const Line, Name, Old: String): String;
var
  At: Integer;
begin
  Result := Old;
  At := Pos('  ' + Name, Line);
  if At > 0 then Result := Trim(Copy(Line, At + 2 + Length(Name), Length(Line)));
end;

// install.ps1 in its black window, then what it wrote says how it ended.
procedure RunInstaller(const Folder: String);
var
  Lines: TArrayOfString;
  Before, I, Code: Integer;
  Running: Boolean;
  Token: String;
begin
  Before := LogLines(Folder, Lines);
  // a log that cannot be read now may be readable later: its old lines are not of this run
  if (Before = 0) and FileExists(Folder + '\zevs-install.log') then Before := 2147483647;
  WizardForm.StatusLabel.Caption := 'The black window asks its questions. Answer there.';
  WizardForm.FilenameLabel.Caption := 'When it says so, press a key in that window.';
  Outcome := 'failed';
  What := '';
  Fix := '';
  Token := GetDateTimeString('yyyymmddhhnnss', #0, #0) + IntToStr(Random(1000000));
  if not Exec(ExpandConstant('{cmd}'), '/d /c .\zevs-setup-run.cmd ' + Token, Folder, SW_SHOWNORMAL,
    ewWaitUntilTerminated, Code) then
  begin
    What := 'The installer could not be started: ' + SysErrorMessage(Code);
    exit;
  end;
  Log('install.ps1 ended with ' + IntToStr(Code));
  // PowerShell ends with 0 after Ctrl+C too: installed only with the line that this run wrote last
  if (Code = 0) and (FirstLine(Folder + '\zevs-install.result') = Token + ' 0') then
  begin
    Outcome := 'done';
    exit;
  end;
  Running := False;
  for I := Before to LogLines(Folder, Lines) - 1 do
  begin
    What := After(Lines[I], 'Stopped: ', What);
    Fix := After(Lines[I], 'What to do: ', Fix);
    if Pos('  Zevs is running: http', Lines[I]) > 0 then Running := True;
  end;
  if Pos(RestartAdvice, Fix) = 1 then Outcome := 'restart'
  else if Running then Outcome := 'warning';
end;

procedure AskToGoOn(const Folder: String);
var
  Command: String;
begin
  if SuppressibleMsgBox('Windows must restart once to finish the installation. That is normal. Setup does not restart it for you.'
    + #13#10#13#10 + 'Should setup go on by itself after you restart?', mbConfirmation, MB_YESNO, IDNO) <> IDYES then exit;
  Command := '"' + ExpandConstant('{cmd}') + '" /c ""' + Folder + '\zevs-setup-run.cmd""';
  // Windows ignores a longer RunOnce entry
  if Length(Command) > 260 then Log('The path is too long to go on by itself.')
  else GoesOn := RegWriteStringValue(HKCU, RunOnceKey, RunName, Command);
end;

// winget's normal way is /SILENT: a person is there and expects Zevs to open. What the Zevs icon runs is opened and
// not waited for, so that winget ends. /VERYSILENT is for automatic runs and opens nothing.
procedure OpenAfterSilent(const Folder: String);
var
  Code: Integer;
begin
  if HasSwitch('/verysilent') then exit;
  // the window would have the administrator rights of setup, and so would Docker Desktop and the browser it opens
  if IsAdmin then
  begin
    Log('Zevs was not opened: setup runs with administrator rights. Open Zevs in the Start menu.');
    exit;
  end;
  if not Exec(ExpandConstant('{cmd}'), '/d /c .\zevs-setup-start.cmd after-setup', Folder, SW_SHOWNORMAL, ewNoWait,
    Code) then
    Log('Zevs could not be opened: ' + SysErrorMessage(Code));
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Folder, Wrong: String;
  Waited: Integer;
begin
  Folder := RemoveBackslash(ExpandConstant('{app}'));
  if CurStep = ssInstall then
  begin
    // Inno goes on after an error of this script and would end with 0: failed until everything is right
    Outcome := 'failed';
    What := 'Not every file of Zevs was put into place.';
    Fix := 'Run the setup file again.';
    CopyFolder := Folder;
    Copying := True;
    WasZevs := HoldsZevs(Folder);
    WasBegun := FileExists(Folder + '\' + Marker);
    // left in the folder while files are being put there, so that a broken-off run can be run again
    ForceDirectories(Folder);
    SaveStringToFile(Folder + '\' + Marker, Target + #13#10, False);
  end;
  if CurStep = ssPostInstall then
  begin
    Copied := True;
    // "Installed apps" shows the version inside this file until it is told
    if Newest then RegWriteStringValue(HKCU, OwnEntry, 'DisplayVersion', Target);
    TakeOver(Folder);
    RemoveLeftovers(Folder);
    Wrong := AllCopied(Folder);
    if Wrong <> '' then
    begin
      // the marker stays: the Start menu icon asks for the setup file then
      What := 'Not every file of Zevs could be replaced: ' + Wrong + '.';
      Fix := 'Run the setup file again. If it says that a file cannot be written, choose Try again.';
      // a silent run shows nothing: the log says which file it was
      Log(What);
      exit;
    end;
    // while the marker is there, install.ps1 and the icon refuse: tried again, and no success when it stays
    Waited := 0;
    repeat
      DeleteFile(Folder + '\' + Marker);
      if not FileExists(Folder + '\' + Marker) then break;
      Sleep(500);
      Waited := Waited + 1;
    until Waited >= Tries;
    if FileExists(Folder + '\' + Marker) then
    begin
      What := 'Setup could not remove the file ' + Marker + ' in the Zevs folder.';
      Fix := 'Close programs that have it open, then run the setup file again.';
      Log(What);
      exit;
    end;
    DeleteFile(Folder + '\' + RemovedNote);
    RegDeleteKeyIncludingSubkeys(HKCU, RememberKey);
    if CompareText(OutsideAccepted, Folder) = 0 then
      SaveStringToFile(Folder + '\' + FolderNote, Utf8Encode(Folder) + #13#10, False);
    // silent: setup does not wait for a black window. The Zevs icon's script goes on with the installation
    if WizardSilent then Outcome := 'done'
    else
    begin
      RunInstaller(Folder);
      if Outcome = 'restart' then AskToGoOn(Folder);
    end;
  end;
  if (CurStep = ssDone) and (Outcome = 'done') and WizardSilent then OpenAfterSilent(Folder);
end;

// A new installation that broke off leaves no folder of our marker alone behind.
procedure DeinitializeSetup;
begin
  if not Copying or Copied or WasZevs or WasBegun then exit;
  DeleteFile(CopyFolder + '\' + Marker);
  // only an empty folder goes
  RemoveDir(CopyFolder);
end;

function Again(const Text: String): String;
begin
  Result := Text;
  StringChangeEx(Result, 'double-click here again', 'open Zevs in the Start menu again', True);
  StringChangeEx(Result, 'Double-click again', 'Open Zevs in the Start menu again', True);
  StringChangeEx(Result, 'double-click again', 'open Zevs in the Start menu again', True);
end;

procedure CurPageChanged(CurPageID: Integer);
var
  Heading, Text: String;
begin
  if CurPageID <> wpFinished then exit;
  if Outcome = 'done' then
  begin
    Heading := 'Zevs is installed';
    Text := 'Zevs is installed and runs in your browser. Next time open Zevs in the Start menu. '
      + 'If you have no password of your own yet, choose it on the page that opens.';
  end else if Outcome = 'warning' then
  begin
    Heading := 'Zevs is installed. Please check it';
    Text := 'The black window had a warning or was closed early. Open Monitor in Zevs and look. '
      + 'If you have no password of your own yet, choose it on the page that opens.';
  end else if Outcome = 'restart' then
  begin
    Heading := 'Restart Windows';
    if GoesOn then
      Text := 'Restart the computer (Restart, not Shut down). Setup then goes on by itself. If no black window opens, open Zevs in the Start menu.'
    else
      Text := 'Restart the computer (Restart, not Shut down), then open Zevs in the Start menu.';
  end else
  begin
    Heading := 'The installation did not finish';
    if What = '' then
      Text := 'Open Zevs in the Start menu to try again, and read the black window.'
    else
      Text := Trim(What + ' ' + Again(Fix));
    if FileExists(ExpandConstant('{app}\zevs-install.log')) then
      Text := Text + #13#10#13#10 + 'Log: ' + ExpandConstant('{app}\zevs-install.log');
  end;
  WizardForm.FinishedHeadingLabel.Caption := Heading;
  WizardForm.FinishedHeadingLabel.AdjustHeight;
  WizardForm.FinishedLabel.Top := WizardForm.FinishedHeadingLabel.Top + WizardForm.FinishedHeadingLabel.Height + ScaleY(12);
  WizardForm.FinishedLabel.Height := WizardForm.FinishedPage.Height - WizardForm.FinishedLabel.Top;
  WizardForm.FinishedLabel.Caption := Text;
end;

function GetCustomSetupExitCode: Integer;
begin
  Result := 0;
  if Outcome = 'failed' then Result := 1;
end;

// whether a silent run may put questions to a person: /SILENT alone, as winget uninstall runs it
function Attended: Boolean;
begin
  Result := not HasSwitch('/verysilent') and not HasSwitch('/suppressmsgboxes');
end;

// A silent uninstall that may ask nothing takes nothing away while Zevs is in Docker, or may be.
function InitializeUninstall: Boolean;
var
  Found, Why: String;
begin
  Result := True;
  if not UninstallSilent or Attended then exit;
  Found := InDocker(True);
  if Found = '' then exit;
  if Found = 'there' then
    Why := 'Zevs is still in Docker, so this silent uninstall removed nothing. Uninstall Zevs in "Installed apps".'
  else
    Why := 'Docker did not say whether Zevs is still there, so nothing was removed. Uninstall Zevs in "Installed apps".';
  Log(Why);
  SuppressibleMsgBox(Why, mbError, MB_OK, IDOK);
  Result := False;
end;

// After "Are you sure", before anything is removed: uninstall.ps1 asks its own questions. Stopping there leaves
// everything as it was.
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Folder, Found: String;
  Code: Integer;
begin
  Folder := RemoveBackslash(ExpandConstant('{app}'));
  if CurUninstallStep = usAppMutexCheck then
  begin
    // silent without Zevs in Docker, or without Docker: there is nothing to ask and no window opens
    if UninstallSilent then
    begin
      Found := InDocker(True);
      if Found = '' then exit;
      if not Attended then Abort;
    end;
    if FileExists(Folder + '\zevs-setup-remove.ps1') and FileExists(Folder + '\uninstall.ps1')
      and FileExists(Folder + '\install.ps1') then
    begin
      Code := -1;
      if not Exec(ExpandConstant('{#Ps}'), '{#PsArgs} .\zevs-setup-remove.ps1', Folder, SW_SHOWNORMAL,
        ewWaitUntilTerminated, Code) or (Code <> RemovedCode) then
      begin
        SuppressibleMsgBox('The uninstall did not finish. The files in the Zevs folder are all still there.' + #13#10#13#10
          + 'If you answered yes in the black window, Zevs may be stopped already or, if Docker was started there, running again. Open Zevs in the Start menu to look, or uninstall it again.',
          mbInformation, MB_OK, IDOK);
        Abort;
      end;
    end else if SuppressibleMsgBox('Files of Zevs are missing, so it cannot be stopped from here. If Zevs runs in Docker, it keeps running.'
      + #13#10#13#10 + 'Remove the rest of the program anyway?', mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) <> IDYES then
      Abort;
  end;
  if CurUninstallStep = usPostUninstall then
  begin
    RemoveLeftovers(Folder);
    // written by AllCopied, so not on Inno's list
    DeleteFile(Folder + '\VERSION');
    // .env and other files of the person stay: the note lets a later setup use this folder again, and the
    // folder is remembered so that it is offered
    // an empty folder goes; with anything of the person in it, it stays with the note. A folder that is a link to
    // another place can be removed with files in it, so .env is looked for first
    if DirExists(Folder) and (FileExists(Folder + '\.env') or not RemoveDir(Folder)) then
    begin
      SaveStringToFile(Folder + '\' + RemovedNote, '{#Version}' + #13#10, False);
      if FileExists(Folder + '\.env') then RegWriteStringValue(HKCU, RememberKey, 'Folder', Folder);
    end;
  end;
end;
