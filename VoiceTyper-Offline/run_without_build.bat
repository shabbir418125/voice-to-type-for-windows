@echo off
REM Python 3.10/3.11 ইনস্টল থাকলে exe ছাড়া সরাসরি চালানোর জন্য
pip install -r requirements.txt
python download_models.py
python voice_typer.py
pause
