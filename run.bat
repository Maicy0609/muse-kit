@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"
set PYTHONIOENCODING=gbk:replace
set "PYTHONPATH=%~dp0src"
title musekit

echo ============================================
echo   musekit - Muse 账号工作流助手
echo   注册 / 登录 / 可用性复核，默认直连美国
echo ============================================
echo.
echo   1. 注册新账号
echo   2. 用已有邮箱登录
echo   3. 复核账号是否可用
echo   4. 看收件箱
echo   5. 环境自检
echo   q. 退出
echo.
set "M="
set /p M=请选择（回车默认 5，先做自检）: 
if "%M%"=="" set M=5

if "%M%"=="1" goto reg
if "%M%"=="2" goto login
if "%M%"=="3" goto verify
if "%M%"=="4" goto mail
if /i "%M%"=="q" goto end
goto doctor

:reg
set "N="
set /p N=输入轮次（回车默认 1）: 
if "%N%"=="" set N=1
echo.
echo === 开始注册 %N% 轮 ===
python -m musekit register --rounds %N%
goto done

:login
set "E="
set /p E=输入已注册邮箱: 
if "%E%"=="" goto done
python -m musekit register --login %E%
goto done

:verify
set "E="
set /p E=输入要复核的邮箱: 
if "%E%"=="" goto done
python -m musekit verify --email %E%
goto done

:mail
python -m musekit mail --limit 10
goto done

:doctor
python -m musekit doctor
goto done

:done
echo.
echo === 结束：账号在 data/accounts.json，日志在 logs/ ===
echo.
pause
:end
endlocal
