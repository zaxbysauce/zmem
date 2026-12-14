# escape=`
FROM python:3.11-windowsservercore-ltsc2022@sha256:41bf6a86f0d715874bf32fa4aa1bebac02f49c999d29f6d74741a90c041ebb4f
SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue';"]
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1 PIP_DISABLE_PIP_VERSION_CHECK=1 `
    NODE_URL=https://nodejs.org/dist/v22.22.2/node-v22.22.2-win-x64.zip `
    NODE_SHA256=7c93e9d92bf68c07182b471aa187e35ee6cd08ef0f24ab060dfff605fcc1c57c `
    MINGIT_URL=https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.1/MinGit-2.56.1-busybox-64-bit.zip `
    MINGIT_SHA256=baa40c1b8d5897826f47c2b819156553b89833bc52cb42cdfca7d1f0faeed34a `
    npm_config_cache=C:\npm-cache
RUN New-Item -ItemType Directory -Force C:\Tools,C:\src,C:\venv,C:\npm-cache,C:\evidence | Out-Null; `
    Invoke-WebRequest -UseBasicParsing $env:NODE_URL -OutFile C:\Tools\node.zip; `
    if ((Get-FileHash C:\Tools\node.zip -Algorithm SHA256).Hash.ToLowerInvariant() -ne $env:NODE_SHA256) { throw 'Node digest mismatch' }; `
    Expand-Archive C:\Tools\node.zip C:\Tools\node-dist; Move-Item C:\Tools\node-dist\node-v22.22.2-win-x64 C:\Tools\node; `
    Invoke-WebRequest -UseBasicParsing $env:MINGIT_URL -OutFile C:\Tools\mingit.zip; `
    if ((Get-FileHash C:\Tools\mingit.zip -Algorithm SHA256).Hash.ToLowerInvariant() -ne $env:MINGIT_SHA256) { throw 'MinGit digest mismatch' }; `
    Expand-Archive C:\Tools\mingit.zip C:\Tools\MinGit; Remove-Item C:\Tools\mingit.zip,C:\Tools\node.zip; `
    python -m venv C:\venv; C:\venv\Scripts\python.exe -m pip install --no-cache-dir --upgrade pip
RUN $containerPath = 'C:\venv\Scripts;C:\Tools\node;C:\Tools\MinGit\cmd;C:\Tools\MinGit\bin;C:\Tools\MinGit\usr\bin;' + $env:PATH; setx /M PATH $containerPath | Out-Null; `
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
WORKDIR C:\src
COPY hermes-plugin/server/requirements.txt hermes-plugin/server/requirements-embeddings.txt hermes-plugin/server/
COPY skills/memory/scripts/requirements-training.txt skills/memory/scripts/
RUN python -m pip install --no-cache-dir --disable-pip-version-check "jsonschema>=4,<5" "pytest>=8" "huggingface_hub>=0.30" "sqlite-vec>=0.1.6,<1.0" -r hermes-plugin/server/requirements.txt -r hermes-plugin/server/requirements-embeddings.txt -r skills/memory/scripts/requirements-training.txt; `
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    python -m pip check; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
COPY deepseek-plugin/package.json deepseek-plugin/package-lock.json deepseek-plugin/
COPY opencode-plugin/package.json opencode-plugin/package-lock.json opencode-plugin/
RUN npm ci --prefix deepseek-plugin --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    npm ci --prefix opencode-plugin --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
COPY . .
RUN git config --system --add safe.directory C:/src; `
    icacls C:\src /grant '*S-1-5-93-2-2:(OI)(CI)M' /T /C /Q | Out-Null; `
    icacls C:\npm-cache /grant '*S-1-5-93-2-2:(OI)(CI)M' /T /C /Q | Out-Null; `
    icacls C:\evidence /grant '*S-1-5-93-2-2:(OI)(CI)M' /T /C /Q | Out-Null; `
    if (-not (Test-Path C:\Tools\MinGit\usr\bin\bash.exe)) { throw 'Pinned MinGit Bash entry point is missing' }; `
    python -c "import mcp, numpy, pyarrow, pytest, sqlite_vec, tokenizers; print('zmem dependency closure OK')"
USER ContainerUser
CMD ["bash", "scripts/ci/windows-container/run-model-absent.sh"]
