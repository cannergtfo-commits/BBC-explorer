@echo off
rem Starts the BBC Explorer window without installing anything (needs Python 3.9+).
cd /d "%~dp0"
start "" pythonw app.py
