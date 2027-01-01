@echo off
chcp 65001 >nul
setlocal EnableExtensions

title 青卷 · 本机识图助手 (127.0.0.1:18787)

set "PORT=18787"
set "APP_DIR=%LOCALAPPDATA%\QingjuanOCR"
set "VENV_DIR=%APP_DIR%\.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "BRIDGE_URL=https://p20230101.github.io/ai-studio-tools/qingjuan/mineru_exam_bridge.py"
set "MIRROR_URL=https://pypi.tuna.tsinghua.edu.cn/simple"

echo ============================================================
echo   青卷 · 本机识图与试卷还原助手（自动检测 / 一键部署）
echo ============================================================
echo.

rem 1. Locate or download mineru_exam_bridge.py
set "BRIDGE_SCRIPT="
if exist "%~dp0mineru_exam_bridge.py" (
    set "BRIDGE_SCRIPT=%~dp0mineru_exam_bridge.py"
) else if exist "%~dp0tools\mineru_exam_bridge.py" (
    set "BRIDGE_SCRIPT=%~dp0tools\mineru_exam_bridge.py"
) else (
    if not exist "%APP_DIR%" mkdir "%APP_DIR%" >nul 2>&1
    set "BRIDGE_SCRIPT=%APP_DIR%\mineru_exam_bridge.py"
    echo [1/3] 未在当前目录找到桥接脚本，正在从官网拉取最新版...
    powershell -NoProfile -ExecutionPolicy ByPass -Command "try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing -Uri '%BRIDGE_URL%' -OutFile '%APP_DIR%\mineru_exam_bridge.py' } catch { Write-Host $_.Exception.Message; exit 1 }"
    if errorlevel 1 (
        echo.
        echo [错误] 下载 mineru_exam_bridge.py 失败，请检查网络连接后重试。
        pause
        exit /b 1
    )
)

rem 2. Priority A: Existing MinerU 4.5.8 runtime
if exist "D:\MinerU\runtime\Scripts\python.exe" (
    echo [就绪] 检测到本机 MinerU 4.5.8 环境，直接启动高精度引擎...
    set "RUN_PY=D:\MinerU\runtime\Scripts\python.exe"
    goto :launch
)

rem 3. Priority B: Existing QingjuanOCR isolated venv
if exist "%VENV_PY%" (
    "%VENV_PY%" -c "import PIL, rapidocr_onnxruntime" >nul 2>&1
    if not errorlevel 1 (
        echo [就绪] 检测到已部署的青卷轻量识图环境，直接启动...
        set "RUN_PY=%VENV_PY%"
        goto :launch
    )
)

rem 4. Priority C: System Python with PIL + (rapidocr_onnxruntime or mineru)
where python >nul 2>&1
if not errorlevel 1 (
    python -c "import PIL; import importlib.util as u; assert u.find_spec('rapidocr_onnxruntime') or u.find_spec('mineru')" >nul 2>&1
    if not errorlevel 1 (
        echo [就绪] 检测到本机 Python 识图依赖齐全，直接启动...
        set "RUN_PY=python"
        goto :launch
    )
)

rem 5. Priority D: Zero-Python clean PC bootstrap via uv + Tsinghua mirror
echo [2/3] 当前电脑尚未安装本机识图依赖，正在自动部署轻量 RapidOCR 环境（仅首次需要约 1 分钟）...
if not exist "%APP_DIR%" mkdir "%APP_DIR%" >nul 2>&1

set "UV_EXE="
for /f "delims=" %%I in ('where uv 2^>nul') do if not defined UV_EXE set "UV_EXE=%%I"
if not defined UV_EXE if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
if not defined UV_EXE if exist "%USERPROFILE%\.cargo\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.cargo\bin\uv.exe"

if not defined UV_EXE (
    echo       正在安装极速 Python 环境管理器 uv...
    powershell -NoProfile -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
    if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
    if not defined UV_EXE if exist "%USERPROFILE%\.cargo\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.cargo\bin\uv.exe"
    if not defined UV_EXE (
        for /f "delims=" %%I in ('where uv 2^>nul') do if not defined UV_EXE set "UV_EXE=%%I"
    )
)

if not defined UV_EXE (
    echo.
    echo [错误] 自动安装 uv 失败，请检查网络或手动安装 Python / Umi-OCR 后重试。
    pause
    exit /b 1
)

if not exist "%VENV_PY%" (
    echo       正在创建独立虚拟环境：%VENV_DIR%
    "%UV_EXE%" venv "%VENV_DIR%"
    if errorlevel 1 (
        echo.
        echo [错误] 创建 Python 虚拟环境失败。
        pause
        exit /b 1
    )
)

echo [3/3] 正在通过清华镜像安装轻量识图引擎（rapidocr-onnxruntime / pillow / pymupdf / opencv）...
"%UV_EXE%" pip install --python "%VENV_PY%" -i "%MIRROR_URL%" rapidocr-onnxruntime pillow pymupdf opencv-python-headless
if errorlevel 1 (
    echo.
    echo [错误] 依赖安装失败，请检查网络连接后重新双击本脚本重试。
    pause
    exit /b 1
)

set "RUN_PY=%VENV_PY%"

:launch
echo.
echo ✅ 青卷本机识图助手已启动 (http://127.0.0.1:%PORT%)，请回到网页点击「检测连接」即可使用！
echo    （使用时请保持本黑色窗口不要关闭；关闭窗口即可停止服务）
echo.
"%RUN_PY%" "%BRIDGE_SCRIPT%" --port %PORT%
if errorlevel 1 (
    echo.
    echo [提示] 识图助手已退出（exit code %ERRORLEVEL%）。
    pause
)
endlocal
