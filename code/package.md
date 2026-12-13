# Building the code archive

Run these commands from the repository root. The archive stores the contents of `code/` at its root, so its evaluator reports are `evaluation/evaluation.md` and `evaluation/usage_report.md`.

## macOS or Linux

```bash
mv code.zip code.previous.zip 2>/dev/null || true
rm -rf submission-stage
mkdir submission-stage
cp -r code/. submission-stage/
rm -rf submission-stage/__pycache__ submission-stage/*/__pycache__ submission-stage/.env
(cd submission-stage && zip -r ../code.zip .)
```

## Windows PowerShell

```powershell
if (Test-Path .\code.zip) { Move-Item -LiteralPath .\code.zip -Destination .\code.previous.zip -Force }
if (Test-Path .\submission-stage) { Remove-Item -LiteralPath .\submission-stage -Recurse -Force }
New-Item -ItemType Directory -Path .\submission-stage | Out-Null
Get-ChildItem -LiteralPath .\code -Force | ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination .\submission-stage -Recurse -Force }
Get-ChildItem -LiteralPath .\submission-stage -Directory -Recurse -Filter __pycache__ | Remove-Item -Recurse -Force
Remove-Item -LiteralPath .\submission-stage\.env -Force -ErrorAction SilentlyContinue
Push-Location .\submission-stage
Compress-Archive -Path .\* -DestinationPath ..\code.zip -Force
Pop-Location
```

Verify the archive has `main.py`, `README.md`, `requirements.txt`, `.env.example`, `evaluation/`, and 500 `traces/case_*.json` entries at its root. It must not contain the kickoff dataset, `.env`, caches, or nested archives. Extract the ZIP contents to `code/` in a clean copy of the repository and run `python code/main.py`; compare the generated `output.csv` byte for byte with the submitted file.
