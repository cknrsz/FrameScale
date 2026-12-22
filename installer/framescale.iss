; FrameScale Windows 用户级单文件安装脚本（Inno Setup 6）
; 默认安装到 %LocalAppData%\Programs\FrameScale\，免管理员 UAC 提权
; 覆盖升级保留用户配置与数据；卸载时自动清理更新残留与空目录，并可选询问是否删除用户数据及默认输出目录（绝不删除用户自选原视频）

#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif

#ifndef DistDir
  #define DistDir "..\dist\FrameScale"
#endif

#ifndef OutputDir
  #define OutputDir "..\dist\release"
#endif

#define MyAppName "FrameScale"
#define MyAppPublisher "FrameScale"
#define MyAppURL "https://github.com/cknrsz/FrameScale"
#define MyAppExeName "FrameScale.exe"
#define MyAppMutex "FrameScale_SingleInstance_Mutex_A7E4C912"

[Setup]
; 固定 AppId GUID（长期不变，与 version.APP_ID_GUID / APP_UNINSTALL_REG_SUBKEY 严格一致）
AppId={{A7E4C912-6B3F-4D8E-9A21-5C8F3E1D4B70}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
VersionInfoVersion={#MyAppVersion}.0
VersionInfoProductName={#MyAppName}
VersionInfoProductVersion={#MyAppVersion}
VersionInfoDescription={#MyAppName} Setup

; 用户级免提权安装：默认 %LocalAppData%\Programs\FrameScale\，绝不弹出 UAC
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\{#MyAppName}
UsePreviousAppDir=yes
DisableProgramGroupPage=yes
DefaultGroupName={#MyAppName}

; 与运行态桌面端互斥量配合，避免覆盖正在运行的进程
AppMutex={#MyAppMutex}
CloseApplications=yes
RestartApplications=no

; 单文件安装包输出配置
OutputDir={#OutputDir}
OutputBaseFilename={#MyAppName}-{#MyAppVersion}-Setup
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}

; 现代向导样式与压缩
WizardStyle=modern
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; 始终先弹出语言选择框，且默认选中列表首项（English）；语言列表与软件 SUPPORTED_LANGUAGES 严格一致
ShowLanguageDialog=yes
LanguageDetectionMethod=none

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "chinesesimplified"; MessagesFile: "languages\ChineseSimplified.isl"
Name: "chinesetraditional"; MessagesFile: "languages\ChineseTraditional.isl"
Name: "japanese"; MessagesFile: "compiler:Languages\Japanese.isl"
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "spanish"; MessagesFile: "compiler:Languages\Spanish.isl"
Name: "german"; MessagesFile: "compiler:Languages\German.isl"
Name: "french"; MessagesFile: "compiler:Languages\French.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[CustomMessages]
english.UninstallConfirmText=Are you sure you want to completely remove FrameScale and all of its components?
english.UninstallRemoveDataCheck=Also delete user data (configuration, task history, caches, logs, and UI cache)
english.UninstallRemoveOutputCheck=Also delete files in the default output folder (%1)
english.UninstallBtnText=Uninstall
chinesesimplified.UninstallConfirmText=确定要完全卸载 FrameScale 及其所有组件吗？
chinesesimplified.UninstallRemoveDataCheck=同时删除用户数据（配置文件、任务记录、缓存、日志及界面缓存）
chinesesimplified.UninstallRemoveOutputCheck=同时删除默认输出目录中的文件（%1）
chinesesimplified.UninstallBtnText=卸载
chinesetraditional.UninstallConfirmText=確定要完全解除安裝 FrameScale 及其所有元件嗎？
chinesetraditional.UninstallRemoveDataCheck=同時刪除使用者資料（設定檔、工作記錄、快取、日誌及介面快取）
chinesetraditional.UninstallRemoveOutputCheck=同時刪除預設輸出資料夾中的檔案（%1）
chinesetraditional.UninstallBtnText=解除安裝
japanese.UninstallConfirmText=FrameScale とそのすべてのコンポーネントを完全に削除してもよろしいですか？
japanese.UninstallRemoveDataCheck=ユーザーデータ（設定ファイル、タスク履歴、キャッシュ、ログ、UI キャッシュ）も削除する
japanese.UninstallRemoveOutputCheck=既定の出力フォルダー内のファイルも削除する（%1）
japanese.UninstallBtnText=アンインストール
korean.UninstallConfirmText=FrameScale 및 모든 구성 요소를 완전히 제거하시겠습니까?
korean.UninstallRemoveDataCheck=사용자 데이터(설정 파일, 작업 기록, 캐시, 로그 및 UI 캐시)도 함께 삭제
korean.UninstallRemoveOutputCheck=기본 출력 폴더의 파일도 함께 삭제(%1)
korean.UninstallBtnText=제거
russian.UninstallConfirmText=Вы действительно хотите полностью удалить FrameScale и все его компоненты?
russian.UninstallRemoveDataCheck=Также удалить пользовательские данные (конфигурацию, историю задач, кэш, журналы и кэш интерфейса)
russian.UninstallRemoveOutputCheck=Также удалить файлы в папке вывода по умолчанию (%1)
russian.UninstallBtnText=Удалить
spanish.UninstallConfirmText=¿Está seguro de que desea desinstalar completamente FrameScale y todos sus componentes?
spanish.UninstallRemoveDataCheck=Eliminar también los datos de usuario (configuración, historial de tareas, cachés, registros y caché de interfaz)
spanish.UninstallRemoveOutputCheck=Eliminar también los archivos de la carpeta de salida predeterminada (%1)
spanish.UninstallBtnText=Desinstalar
german.UninstallConfirmText=Möchten Sie FrameScale und alle zugehörigen Komponenten wirklich vollständig entfernen?
german.UninstallRemoveDataCheck=Benutzerdaten ebenfalls löschen (Konfiguration, Aufgabenverlauf, Caches, Protokolle und UI-Cache)
german.UninstallRemoveOutputCheck=Dateien im Standard-Ausgabeordner ebenfalls löschen (%1)
german.UninstallBtnText=Deinstallieren
french.UninstallConfirmText=Voulez-vous vraiment désinstaller complètement FrameScale et tous ses composants ?
french.UninstallRemoveDataCheck=Supprimer également les données utilisateur (configuration, historique des tâches, caches, journaux et cache d’interface)
french.UninstallRemoveOutputCheck=Supprimer également les fichiers du dossier de sortie par défaut (%1)
french.UninstallBtnText=Désinstaller

[Files]
; 打包 --onedir 程序本体；不包含也不覆盖用户配置、data/、output/、logs/
Source: "{#DistDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
#ifdef BundledToolsDir
; 可选：一并打包内置 FFmpeg 与 Video2X CLI 运行时到 {app}\tools\
Source: "{#BundledToolsDir}\*"; DestDir: "{app}\tools"; Flags: ignoreversion recursesubdirs createallsubdirs
#endif

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent

[Code]
function MapInnoLanguageToAppCode(const LangName: string): string;
begin
  if LangName = 'chinesesimplified' then
    Result := 'zh-CN'
  else if LangName = 'chinesetraditional' then
    Result := 'zh-TW'
  else if LangName = 'japanese' then
    Result := 'ja'
  else if LangName = 'korean' then
    Result := 'ko'
  else if LangName = 'russian' then
    Result := 'ru'
  else if LangName = 'spanish' then
    Result := 'es'
  else if LangName = 'german' then
    Result := 'de'
  else if LangName = 'french' then
    Result := 'fr'
  else
    Result := 'en';
end;

procedure WriteSelectedLanguageToConfig(const AppLang: string);
var
  ConfigPath: string;
  RawBytes: AnsiString;
  KeyPos, ColonPos, ValStart, ValEnd, BracePos, I: Integer;
  NewBytes: AnsiString;
  AppLangAnsi: AnsiString;
begin
  ConfigPath := ExpandConstant('{app}\framescale.config.json');
  AppLangAnsi := AnsiString(AppLang);

  if not FileExists(ConfigPath) then
  begin
    NewBytes := '{' + #13#10 + '  "language": "' + AppLangAnsi + '"' + #13#10 + '}' + #13#10;
    SaveStringToFile(ConfigPath, NewBytes, False);
    Exit;
  end;

  if not LoadStringFromFile(ConfigPath, RawBytes) then
    Exit;

  KeyPos := Pos('"language"', RawBytes);
  if KeyPos > 0 then
  begin
    ColonPos := 0;
    for I := KeyPos + Length('"language"') to Length(RawBytes) do
    begin
      if RawBytes[I] = ':' then
      begin
        ColonPos := I;
        Break;
      end;
    end;
    if ColonPos > 0 then
    begin
      ValStart := 0;
      ValEnd := 0;
      for I := ColonPos + 1 to Length(RawBytes) do
      begin
        if RawBytes[I] = '"' then
        begin
          if ValStart = 0 then
            ValStart := I
          else
          begin
            ValEnd := I;
            Break;
          end;
        end;
      end;
      if (ValStart > 0) and (ValEnd > ValStart) then
      begin
        NewBytes := Copy(RawBytes, 1, ValStart) + AppLangAnsi + Copy(RawBytes, ValEnd, Length(RawBytes) - ValEnd + 1);
        SaveStringToFile(ConfigPath, NewBytes, False);
        Exit;
      end;
    end;
  end;

  BracePos := Pos('{', RawBytes);
  if BracePos > 0 then
  begin
    NewBytes := Copy(RawBytes, 1, BracePos) + #13#10 + '  "language": "' + AppLangAnsi + '",' + Copy(RawBytes, BracePos + 1, Length(RawBytes) - BracePos);
    SaveStringToFile(ConfigPath, NewBytes, False);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    WriteSelectedLanguageToConfig(MapInnoLanguageToAppCode(ActiveLanguage));
  end;
end;

function DirHasEntries(const DirPath: string): Boolean;
var
  FindRec: TFindRec;
begin
  Result := False;
  if not DirExists(DirPath) then
    Exit;
  if FindFirst(AddBackslash(DirPath) + '*', FindRec) then
  begin
    try
      repeat
        if (FindRec.Name <> '.') and (FindRec.Name <> '..') then
        begin
          Result := True;
          Break;
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;
end;

procedure CleanupUpdateLeftovers(const AppDir: string);
var
  FindRec: TFindRec;
  ItemPath: string;
begin
  DeleteFile(AddBackslash(AppDir) + '.framescale_update_cleanup.json');
  DelTree(AddBackslash(AppDir) + '.framescale_update_staging', True, True, True);
  DelTree(AddBackslash(AppDir) + 'framescale_update_staging', True, True, True);
  if FindFirst(AddBackslash(AppDir) + '.framescale_update_bak_*', FindRec) then
  begin
    try
      repeat
        if (FindRec.Name <> '.') and (FindRec.Name <> '..') then
        begin
          ItemPath := AddBackslash(AppDir) + FindRec.Name;
          if (FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then
            DelTree(ItemPath, True, True, True)
          else
            DeleteFile(ItemPath);
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;
end;

function ShowUninstallConfirmDialog(var RemoveUserData, RemoveOutputDir: Boolean): Boolean;
var
  Form: TSetupForm;
  PromptLabel: TNewStaticText;
  DataCheck, OutputCheck: TNewCheckBox;
  UninstallBtn, CancelBtn: TNewButton;
  AppDir, OutputDir, OutputCheckText: string;
  HasOutputFiles: Boolean;
  CurTop: Integer;
begin
  Result := False;
  RemoveUserData := False;
  RemoveOutputDir := False;

  AppDir := ExpandConstant('{app}');
  OutputDir := AddBackslash(AppDir) + 'output';
  HasOutputFiles := DirHasEntries(OutputDir);

  Form := CreateCustomForm(ScaleX(460), ScaleY(200), False, False);
  try
    Form.Caption := FmtMessage(SetupMessage(msgUninstallAppFullTitle), ['{#MyAppName}']);
    Form.Position := poScreenCenter;
    Form.BorderStyle := bsDialog;

    CurTop := ScaleY(16);

    PromptLabel := TNewStaticText.Create(Form);
    PromptLabel.Parent := Form;
    PromptLabel.Left := ScaleX(16);
    PromptLabel.Top := CurTop;
    PromptLabel.Width := Form.ClientWidth - ScaleX(32);
    PromptLabel.WordWrap := True;
    PromptLabel.AutoSize := True;
    PromptLabel.Caption := CustomMessage('UninstallConfirmText');
    CurTop := PromptLabel.Top + PromptLabel.Height + ScaleY(16);

    DataCheck := TNewCheckBox.Create(Form);
    DataCheck.Parent := Form;
    DataCheck.Left := ScaleX(16);
    DataCheck.Top := CurTop;
    DataCheck.Width := Form.ClientWidth - ScaleX(32);
    DataCheck.Height := ScaleY(34);
    DataCheck.Checked := False;
    DataCheck.Caption := CustomMessage('UninstallRemoveDataCheck');
    CurTop := DataCheck.Top + DataCheck.Height + ScaleY(8);

    OutputCheck := nil;
    if HasOutputFiles then
    begin
      OutputCheckText := CustomMessage('UninstallRemoveOutputCheck');
      StringChangeEx(OutputCheckText, '%1', OutputDir, True);

      OutputCheck := TNewCheckBox.Create(Form);
      OutputCheck.Parent := Form;
      OutputCheck.Left := ScaleX(16);
      OutputCheck.Top := CurTop;
      OutputCheck.Width := Form.ClientWidth - ScaleX(32);
      OutputCheck.Height := ScaleY(34);
      OutputCheck.Checked := False;
      OutputCheck.Caption := OutputCheckText;
      CurTop := OutputCheck.Top + OutputCheck.Height + ScaleY(8);
    end;

    CurTop := CurTop + ScaleY(10);

    CancelBtn := TNewButton.Create(Form);
    CancelBtn.Parent := Form;
    CancelBtn.Width := ScaleX(88);
    CancelBtn.Height := ScaleY(26);
    CancelBtn.Left := Form.ClientWidth - ScaleX(16) - CancelBtn.Width;
    CancelBtn.Top := CurTop;
    CancelBtn.Caption := SetupMessage(msgButtonCancel);
    CancelBtn.ModalResult := mrCancel;
    CancelBtn.Cancel := True;
    CancelBtn.Default := True;

    UninstallBtn := TNewButton.Create(Form);
    UninstallBtn.Parent := Form;
    UninstallBtn.Width := ScaleX(96);
    UninstallBtn.Height := ScaleY(26);
    UninstallBtn.Left := CancelBtn.Left - ScaleX(8) - UninstallBtn.Width;
    UninstallBtn.Top := CurTop;
    UninstallBtn.Caption := CustomMessage('UninstallBtnText');
    UninstallBtn.ModalResult := mrOk;

    Form.ClientHeight := CancelBtn.Top + CancelBtn.Height + ScaleY(16);

    if Form.ShowModal = mrOk then
    begin
      RemoveUserData := DataCheck.Checked;
      if OutputCheck <> nil then
        RemoveOutputDir := OutputCheck.Checked;
      Result := True;
    end;
  finally
    Form.Free;
  end;
end;

function InitializeUninstall(): Boolean;
var
  RemoveUserData, RemoveOutputDir: Boolean;
  Params: string;
  ResultCode: Integer;
begin
  if UninstallSilent then
  begin
    Result := True;
    Exit;
  end;

  if not ShowUninstallConfirmDialog(RemoveUserData, RemoveOutputDir) then
  begin
    Result := False;
    Exit;
  end;

  Params := '/SILENT';
  if RemoveUserData then
    Params := Params + ' /REMOVEUSERDATA=1';
  if RemoveOutputDir then
    Params := Params + ' /REMOVEOUTPUTDIR=1';

  Exec(ExpandConstant('{uninstallexe}'), Params, ExpandConstant('{tmp}'), SW_SHOW, ewNoWait, ResultCode);
  Result := False;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  AppDir, LocalDataDir, DataDir, LogsDir, OutputDir: string;
  ConfigPath, ConfigTmpPath, ConfigBakPath: string;
  ShouldRemoveData, ShouldRemoveOutput: Boolean;
begin
  if CurUninstallStep <> usPostUninstall then
    Exit;

  AppDir := ExpandConstant('{app}');
  LocalDataDir := ExpandConstant('{localappdata}\FrameScale');
  DataDir := AddBackslash(AppDir) + 'data';
  LogsDir := AddBackslash(AppDir) + 'logs';
  OutputDir := AddBackslash(AppDir) + 'output';
  ConfigPath := AddBackslash(AppDir) + 'framescale.config.json';
  ConfigTmpPath := AddBackslash(AppDir) + 'framescale.config.json.tmp';
  ConfigBakPath := AddBackslash(AppDir) + 'framescale.config.json.bak';

  // 1. 始终清理应用内部更新残留（非用户数据）
  CleanupUpdateLeftovers(AppDir);

  // 2. 按卸载开始时用户勾选的复选框决定是否删除用户数据与默认输出目录
  ShouldRemoveData := ExpandConstant('{param:REMOVEUSERDATA|0}') = '1';
  if ShouldRemoveData then
  begin
    DeleteFile(ConfigPath);
    DeleteFile(ConfigTmpPath);
    DeleteFile(ConfigBakPath);
    DelTree(DataDir, True, True, True);
    DelTree(LogsDir, True, True, True);
    DelTree(LocalDataDir, True, True, True);
  end;

  ShouldRemoveOutput := ExpandConstant('{param:REMOVEOUTPUTDIR|0}') = '1';
  if ShouldRemoveOutput then
  begin
    DelTree(OutputDir, True, True, True);
  end;

  // 3. 始终清理空目录，确保完全卸载时不会残留空文件夹
  if DirExists(OutputDir) and (not DirHasEntries(OutputDir)) then
    RemoveDir(OutputDir);
  if DirExists(DataDir) and (not DirHasEntries(DataDir)) then
    RemoveDir(DataDir);
  if DirExists(LogsDir) and (not DirHasEntries(LogsDir)) then
    RemoveDir(LogsDir);
  if DirExists(LocalDataDir) and (not DirHasEntries(LocalDataDir)) then
    RemoveDir(LocalDataDir);
  if DirExists(AppDir) and (not DirHasEntries(AppDir)) then
    RemoveDir(AppDir);
end;
