# Deploying the AMD Agent to Azure App Service

## Step 0 — find out what your deployment is actually running

Optional components fail silently, so you cannot tell from the outside whether
Docling is installed, whether OCR is possible, or whether the real Damen
guidelines were loaded. Ask the app:

```
https://<your-app>.azurewebsites.net/api/health
```

```json
{
  "status": "ok",
  "runtime": {
    "azure_configured": true,
    "azure_deployment": "gpt-4.1",
    "docling_installed": false,
    "docling_enabled": false,
    "pymupdf_installed": true,
    "ocr_installed": false,
    "guidelines_docx_loaded": false,
    "ai_cache_enabled": true,
    "max_workers": 4
  }
}
```

The same report is written to the log at every startup. Read it **before**
changing settings — it tells you which of the causes below actually applies.

## Diagnosing a slow or apparently frozen extraction

The grey line under the spinner now always shows elapsed time, and every long
stage emits a heartbeat. Read the message to locate the stall:

| Message | Stage | Likely cause and fix |
|---|---|---|
| `Reading <file>… (Nm elapsed)` and `docling_enabled: true` | Docling model load | Set `AMD_ENABLE_DOCLING=false`. Measured 21.8 s → 0.05 s on the sample manual; far worse on 1 vCPU, plus a ~500 MB HuggingFace download on first use. |
| `Reading <file>… (Nm elapsed)` and `docling_enabled: false` | pdfplumber | CPU-bound text and table extraction. Expect minutes for a 100+ page manual on a B1. Use a bigger plan or fewer/smaller manuals. |
| `Extracting images from <file>…` | PyMuPDF page rendering | CPU-bound. A bigger plan is the only real fix. |
| `AI analysis of <file>… (Nm elapsed)` | Waiting on Azure OpenAI | Check the deployment name, quota and rate limits. Reasoning models are slow by nature. |
| `no update for Nm` appears | Nothing is reporting progress | Check the log stream — the worker may have been recycled. |

Watch the server side live:

```
az webapp log tail --name <app-name> --resource-group <rg>
```

A parse taking over 30 seconds logs an explicit warning naming the
`AMD_ENABLE_DOCLING` switch.

## Startup command

App Service will not start this app correctly by autodetection. Set the
**Startup Command** to:

```
bash /home/site/wwwroot/startup.sh
```

> **`--workers 1` is mandatory, not a tuning choice.** Extraction sessions and
> progress live in in-memory dictionaries. With two or more workers the
> browser's status poll hits a process that has never seen the session, gets a
> 404, and the UI reports the extraction as lost. `startup.sh` enforces this.
>
> `startup.sh` must keep **LF line endings**. CRLF makes Linux fail with a
> cryptic `bash\r: No such file or directory`. A test enforces this.

## Dependencies

`requirements.txt` is deliberately kept light, because App Service installs it
on every build. The heavy optional extras live in `requirements-optional.txt`
and must **not** be installed on a small plan:

- `docling` pulls in PyTorch (~2 GB). It will slow or break the Oryx build,
  can exceed the disk quota on Basic tiers, and can OOM a 1.75 GB worker.
- `ocrmypdf` additionally needs the Tesseract binary, which App Service's
  Python image does not provide.

Locally, for best extraction quality:

```
pip install -r requirements.txt -r requirements-optional.txt
```

## App settings

| Setting | Value | Why |
|---|---|---|
| `AZURE_OPENAI_API_KEY` | your key | Live extraction |
| `AZURE_OPENAI_ENDPOINT` | `https://<res>.services.ai.azure.com/openai/v1` | OpenAI-compatible route |
| `AZURE_OPENAI_DEPLOYMENT` | e.g. `gpt-4.1` | Model deployment name |
| `SCM_DO_BUILD_DURING_DEPLOYMENT` | `true` | Installs `requirements.txt` |
| `AMD_ENABLE_DOCLING` | `false` | Only matters if docling is installed |
| `AMD_MAX_WORKERS` | `1` or `2` | 4 threads on 1 vCPU just thrash |
| `AMD_HEARTBEAT_SECONDS` | `5` | Progress heartbeat interval |
| `WEBSITES_CONTAINER_START_TIME_LIMIT` | `600` | Room for a slow first boot |

The app reads `$PORT` automatically and binds `0.0.0.0` when it detects App
Service (via `WEBSITE_SITE_NAME`). Locally it binds `127.0.0.1` so uploaded
manuals are not exposed on the network; override with `AMD_HOST`.

## Platform settings

- **Always On: On.** Without it the site unloads after ~20 minutes idle and any
  extraction running in a background thread is killed mid-run.
- **ARR affinity: On** if you ever scale out past one instance — sessions are
  per-instance and are not shared.
- **Plan size.** B1 (1 vCPU / 1.75 GB) is the practical floor, and only without
  Docling. If your manuals depend on complex merged-cell schedule tables and you
  want Docling's quality, move to P1v3 — do not try to run it on B1.

## Deploying

From the project root (no git repo required):

```powershell
# 1. Build a clean zip, excluding local-only junk
$exclude = @('.venv','venv','__pycache__','.pytest_cache','.cache','logs',
             'output','.git','.env','.claude','.vscode','node_modules')
$staging = Join-Path $env:TEMP 'amd_deploy'
Remove-Item $staging -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory $staging | Out-Null
Get-ChildItem -Force | Where-Object { $exclude -notcontains $_.Name } |
  ForEach-Object { Copy-Item $_.FullName -Destination $staging -Recurse -Force }
Compress-Archive -Path "$staging\*" -DestinationPath "$env:TEMP\amd.zip" -Force

# 2. Push it
az webapp deploy --resource-group <rg> --name <app-name> `
                 --src-path "$env:TEMP\amd.zip" --type zip

# 3. Verify
az webapp restart --resource-group <rg> --name <app-name>
curl https://<app-name>.azurewebsites.net/api/health
```

Never deploy `.env` — set secrets as App Settings instead.

## Known constraints of this deployment

- **State is in memory.** Restarting or redeploying loses in-flight extractions
  and makes previously generated download links return 404.
- **Output is temporary.** Generated files live in a temp directory with a
  24-hour TTL on ephemeral instance storage.
- **No authentication.** Anyone who can reach the site can upload manuals and
  download generated plans. Put App Service Authentication in front of it, or
  restrict access with IP rules or a private endpoint.
