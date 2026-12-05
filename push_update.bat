@echo off
title Push Update to GitHub (dylyden/download-short-film)
cd /d "%~dp0"
echo ========================================================
echo   PUBLISH UPDATE TO GITHUB (dylyden/download-short-film)
echo ========================================================
echo.

REM Ensure git repo is initialized and author identity is set
if not exist ".git" (
    echo Initializing Git repository...
    git init
)
git branch -M main
git config user.name "dylyden"
git config user.email "dylyden@users.noreply.github.com"
git remote set-url origin https://github.com/dylyden/download-short-film.git 2>nul || git remote add origin https://github.com/dylyden/download-short-film.git

set /p NEW_VER="Enter new version number (digits only, e.g. 18.4.0) [leave blank to keep current]: "
set /p CHANGELOG="Enter update changelog message [default: Bug fixes and extractor updates]: "
if "%CHANGELOG%"=="" set "CHANGELOG=Bug fixes and extractor updates"

set "PY_EXE=python"
if exist "%~dp0python311\python.exe" (
    set "PY_EXE=%~dp0python311\python.exe"
)

"%PY_EXE%" -c "import os, re, sys, json, time, zipfile; sys.path.insert(0, os.getcwd()); sys.path.append(os.path.join(os.getcwd(), 'app.zip')); p='version.json'; d=json.load(open(p,'r',encoding='utf-8')) if os.path.exists(p) else {}; raw_v=sys.argv[1].strip(); m_v=re.search(r'(\d+(?:\.\d+)*)', raw_v); clean_v=m_v.group(1) if m_v else ''; c=sys.argv[2].strip(); d['version']=clean_v if clean_v else d.get('version','18.4.0'); d['manifest_url']='https://raw.githubusercontent.com/dylyden/download-short-film/main/version.json'; d['download_url']='https://github.com/dylyden/download-short-film/archive/refs/heads/main.zip'; d['changelog']=c; d['updated_at']=time.strftime('%%Y-%%m-%%d %%H:%%M:%%S'); json.dump(d,open(p,'w',encoding='utf-8'),indent=2); print('Updated version.json -> v' + d['version']); import server; server.rebuild_local_app_zip(); print('Rebuilt app.zip successfully'); patch_name=f'Client_Quick_Patch_v{d[\"version\"]}.zip'; core_files=['server.py','toonspace_provider.py','meta_ads_provider.py','hongguo_v5_provider.py','app.js','index.html','style.css','app.zip','version.json','run.py','start_tool.bat','favicon.ico']; zout=zipfile.ZipFile(patch_name,'w',zipfile.ZIP_DEFLATED); [zout.write(f,f) for f in core_files if os.path.exists(f)]; [zout.write(os.path.join(r,fn), os.path.relpath(os.path.join(r,fn), os.getcwd()).replace('\\\\','/')) for r,_,fs in os.walk('icons') for fn in fs] if os.path.isdir('icons') else None; zout.close(); print('Built offline recovery archive -> ' + patch_name)" "%NEW_VER%" "%CHANGELOG%"

echo.
echo Staging core update & provider files...
git add .gitignore version.json server.py toonspace_provider.py meta_ads_provider.py hongguo_v5_provider.py app.js index.html style.css app.zip run.py start_tool.bat favicon.ico icons push_update.bat
git commit -m "Release update %NEW_VER%: %CHANGELOG%"
echo.
echo Pushing to https://github.com/dylyden/download-short-film.git ...
git push -u origin main --force

if %ERRORLEVEL% EQU 0 (
    echo.
    echo ========================================================
    echo [SUCCESS] Update pushed! All users clicking "Check Update" will now receive this version.
    echo ========================================================
) else (
    echo.
    echo ========================================================
    echo [WARNING] Git push required sign-in or failed. Please sign in to GitHub if prompted and run again.
    echo ========================================================
)
pause
