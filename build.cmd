@echo off
rem Builds "dist\PhotosBackup.exe". Made with Python 3.15; the first run downloads the packages in requirements.txt.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  python -m venv .venv || exit /b 1
  .venv\Scripts\python -m pip install -r requirements.txt || exit /b 1
)
.venv\Scripts\python -m PyInstaller --noconfirm --onefile --windowed --name "PhotosBackup" --icon "%CD%\assets\icon.ico" --collect-submodules blackboxprotobuf --workpath build --specpath build --add-data "%CD%\index.html;." --add-data "%CD%\extension;extension" app.py
