@echo off
echo ============================================================
echo   Eurocode 7 & 2 ETABS Foundation Design Suite v3
echo ============================================================
if not exist .venv (
    echo Creating Python virtual environment...
    python -m venv .venv
)
call .venv\Scripts\activate.bat
pip install -r requirements.txt
streamlit run app.py
pause
