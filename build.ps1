# Builds dist\GhostCraft.exe (one file, no console window). Needs: py -m pip install pywebview pyinstaller
py -m PyInstaller --noconfirm --clean --onefile --windowed --name GhostCraft `
  --icon "$PSScriptRoot\icon.ico" `
  --add-data "$PSScriptRoot\index.html;." `
  --add-data "$PSScriptRoot\stats-data.json;." `
  --paths "$PSScriptRoot" `
  --distpath "$PSScriptRoot\dist" --workpath "$PSScriptRoot\build" --specpath "$PSScriptRoot\build" `
  "$PSScriptRoot\app.py"
