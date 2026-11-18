@echo off
cd /d "%~dp0"
pip install -r requirements.txt -q
streamlit run dn_app.py
pause
