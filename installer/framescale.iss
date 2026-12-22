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
english.UninstallRemoveDataPrompt=Do you also want to delete FrameScale user data (configuration, task history, caches, logs, and UI cache)?%n%nChoose "No" if you plan to reinstall later and keep your settings.
english.UninstallRemoveOutputPrompt=Files were found in the default output folder:%n%1%n%nDo you also want to delete this output folder and its files?
chinesesimplified.UninstallRemoveDataPrompt=是否同时删除 FrameScale 的用户数据（配置文件、任务记录、缓存、日志及界面缓存）？%n%n如果之后计划重新安装并保留设置，请选择“否”。
chinesesimplified.UninstallRemoveOutputPrompt=检测到默认输出目录中仍有文件：%n%1%n%n是否一并删除该输出目录及其中的文件？
chinesetraditional.UninstallRemoveDataPrompt=是否同時刪除 FrameScale 的使用者資料（設定檔、工作記錄、快取、日誌及介面快取）？%n%n如果之後計畫重新安裝並保留設定，請選擇「否」。
chinesetraditional.UninstallRemoveOutputPrompt=偵測到預設輸出資料夾中仍有檔案：%n%1%n%n是否一併刪除該輸出資料夾及其中的檔案？
japanese.UninstallRemoveDataPrompt=FrameScale のユーザーデータ（設定ファイル、タスク履歴、キャッシュ、ログ、UI キャッシュ）も削除しますか？%n%n後で再インストールして設定を引き継ぐ場合は「いいえ」を選択してください。
japanese.UninstallRemoveOutputPrompt=既定の出力フォルダーにファイルが残っています：%n%1%n%nこの出力フォルダーと中のファイルも削除しますか？
korean.UninstallRemoveDataPrompt=FrameScale 사용자 데이터(설정 파일, 작업 기록, 캐시, 로그 및 UI 캐시)도 삭제하시겠습니까?%n%n나중에 다시 설치하여 설정을 유지하려면 "아니요"를 선택하세요.
korean.UninstallRemoveOutputPrompt=기본 출력 폴더에 파일이 남아 있습니다:%n%1%n%n이 출력 폴더와 내부 파일도 함께 삭제하시겠습니까?
russian.UninstallRemoveDataPrompt=Удалить также пользовательские данные FrameScale (конфигурацию, историю задач, кэш, журналы и кэш интерфейса)?%n%nВыберите «Нет», если планируете переустановить программу с сохранением настроек.
russian.UninstallRemoveOutputPrompt=В папке вывода по умолчанию обнаружены файлы:%n%1%n%nУдалить эту папку вместе со всеми файлами?
spanish.UninstallRemoveDataPrompt=¿Desea eliminar también los datos de usuario de FrameScale (configuración, historial de tareas, cachés, registros y caché de interfaz)?%n%nElija «No» si planea reinstalar más adelante conservando sus ajustes.
spanish.UninstallRemoveOutputPrompt=Se encontraron archivos en la carpeta de salida predeterminada:%n%1%n%n¿Desea eliminar también esta carpeta y su contenido?
german.UninstallRemoveDataPrompt=Möchten Sie auch die Benutzerdaten von FrameScale löschen (Konfiguration, Aufgabenverlauf, Caches, Protokolle und UI-Cache)?%n%nWählen Sie „Nein“, wenn Sie die Anwendung später mit den aktuellen Einstellungen erneut installieren möchten.
german.UninstallRemoveOutputPrompt=Im Standard-Ausgabeordner wurden Dateien gefunden:%n%1%n%nMöchten Sie diesen Ausgabeordner samt Inhalt ebenfalls löschen?
french.UninstallRemoveDataPrompt=Souhaitez-vous également supprimer les données utilisateur de FrameScale (configuration, historique des tâches, caches, journaux et cache d’interface) ?%n%nChoisissez « Non » si vous prévoyez de réinstaller l’application en conservant vos paramètres.
french.UninstallRemoveOutputPrompt=Des fichiers ont été détectés dans le dossier de sortie par défaut :%n%1%n%nSouhaitez-vous également supprimer ce dossier et son contenu ?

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

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  AppDir, LocalDataDir, DataDir, LogsDir, OutputDir: string;
  ConfigPath, ConfigTmpPath, ConfigBakPath: string;
  HasUserData, HasOutputFiles: Boolean;
  OutputPrompt: string;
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

  // 2. 非静默卸载时，按需询问是否删除用户数据与非空默认输出目录（默认“否”）
  if not UninstallSilent then
  begin
    HasUserData := FileExists(ConfigPath) or FileExists(ConfigTmpPath) or FileExists(ConfigBakPath) or
      DirHasEntries(DataDir) or DirHasEntries(LogsDir) or DirHasEntries(LocalDataDir);
    if HasUserData then
    begin
      if MsgBox(CustomMessage('UninstallRemoveDataPrompt'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      begin
        DeleteFile(ConfigPath);
        DeleteFile(ConfigTmpPath);
        DeleteFile(ConfigBakPath);
        DelTree(DataDir, True, True, True);
        DelTree(LogsDir, True, True, True);
        DelTree(LocalDataDir, True, True, True);
      end;
    end;

    HasOutputFiles := DirHasEntries(OutputDir);
    if HasOutputFiles then
    begin
      OutputPrompt := CustomMessage('UninstallRemoveOutputPrompt');
      StringChangeEx(OutputPrompt, '%1', OutputDir, True);
      if MsgBox(OutputPrompt, mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      begin
        DelTree(OutputDir, True, True, True);
      end;
    end;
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
