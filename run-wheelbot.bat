@echo off
rem Runs the wheel bot from this folder and appends its output to wheelbot.log.
cd /d "%~dp0"
py -m wheelbot -c config.toml run --live-orders >> wheelbot.log 2>&1
