# escape=`
FROM python:3.11-windowsservercore-ltsc2022@sha256:41bf6a86f0d715874bf32fa4aa1bebac02f49c999d29f6d74741a90c041ebb4f
SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue';"]
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1 PIP_DISABLE_PIP_VERSION_CHECK=1 `
    NODE_URL=https://nodejs.org/dist/v22.22.2/node-v22.22.2-win-x64.zip `
    NODE_SHA256=7c93e9d92bf68c07182b471aa187e35ee6cd08ef0f24ab060dfff605fcc1c57c `
    npm_config_cache=C:\npm-cache
# The documented model-absent and embedding drivers require Bash, not BusyBox ash.
# VC++ runtime (pinned): onnxruntime's pybind extension needs msvcp140/vcruntime140_1,
# which the Server Core python image does not ship. Some runners receive other bytes for
# this URL: log what arrived, then retry. Only a file that matches the pin is installed.
RUN New-Item -ItemType Directory -Force C:\Tools | Out-Null; `
    $file = 'C:\Tools\vc_redist.exe'; `
    $pin = 'cc0ff0eb1dc3f5188ae6300faef32bf5beeba4bdd6e8e445a9184072096b713b'; `
    $waits = 5, 15, 30; $verified = $false; $failure = 'VC redist was not downloaded'; `
    foreach ($attempt in 1..4) { `
        $got = $null; `
        try { `
            $r = Invoke-WebRequest -UseBasicParsing -DisableKeepAlive -TimeoutSec 60 'https://download.visualstudio.microsoft.com/download/pr/3d45ef10-4d79-4d96-ba6f-3b0615ee9602/CC0FF0EB1DC3F5188AE6300FAEF32BF5BEEBA4BDD6E8E445A9184072096B713B/VC_redist.x64.exe'; `
            $body = $r.RawContentStream.ToArray(); `
            [IO.File]::WriteAllBytes($file, $body); `
            $got = (Get-FileHash $file -Algorithm SHA256).Hash.ToLowerInvariant() `
        } catch { `
            $failure = 'VC redist download failed on attempt {0} of 4: {1}' -f $attempt, $_.Exception.Message; `
            Write-Host $failure `
        }; `
        if ($got -eq $pin) { $verified = $true; break }; `
        if ($got) { `
            $failure = 'VC redist digest mismatch on attempt {0} of 4' -f $attempt; `
            Write-Host ('=== BEGIN {0} ===' -f $failure); `
            Write-Host ('length: {0} bytes' -f (Get-Item $file).Length); `
            Write-Host ('sha256 got: {0}' -f $got); `
            Write-Host ('sha256 expected: {0}' -f $pin); `
            Write-Host ('first 16 bytes: {0}' -f [BitConverter]::ToString($body, 0, [Math]::Min(16, $body.Length))); `
            Write-Host ('http status: {0}' -f $r.StatusCode); `
            foreach ($h in $r.Headers.GetEnumerator()) { Write-Host ('header {0}: {1}' -f $h.Key, $h.Value) }; `
            Write-Host ('=== END {0} ===' -f $failure) `
        }; `
        Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue; `
        if ($attempt -lt 4) { Start-Sleep -Seconds ($waits[$attempt - 1]) } `
    }; `
    if (-not $verified) { throw $failure }; `
    $p = Start-Process -FilePath C:\Tools\vc_redist.exe -ArgumentList '/install','/quiet','/norestart' -Wait -PassThru; `
    if ($p.ExitCode -ne 0 -and $p.ExitCode -ne 3010) { throw "VC redist install failed: $($p.ExitCode)" }; `
    Remove-Item -LiteralPath C:\Tools\vc_redist.exe -Force

RUN New-Item -ItemType Directory -Force C:\Tools,C:\src,C:\npm-cache,C:\evidence,C:\t | Out-Null; `
    Invoke-WebRequest -UseBasicParsing $env:NODE_URL -OutFile C:\Tools\node.zip; `
    if ((Get-FileHash C:\Tools\node.zip -Algorithm SHA256).Hash.ToLowerInvariant() -ne $env:NODE_SHA256) { throw 'Node digest mismatch' }; `
    Expand-Archive C:\Tools\node.zip C:\Tools\node-dist; Move-Item C:\Tools\node-dist\node-v22.22.2-win-x64 C:\Tools\node; `
    Invoke-WebRequest -UseBasicParsing 'https://github.com/ip7z/7zip/releases/download/26.01/7zr.exe' -OutFile C:\Tools\7zr.exe; `
    if ((Get-FileHash C:\Tools\7zr.exe -Algorithm SHA256).Hash.ToLowerInvariant() -ne 'abcf64ae1cbafddb5395e4cdd3bdc7e3e0561d54a0c6380e3dd43bdbffe519a2') { throw '7-Zip digest mismatch' }; `
    Invoke-WebRequest -UseBasicParsing 'https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/PortableGit-2.56.1.2-64-bit.7z.exe' -OutFile C:\Tools\git.7z.exe; `
    if ((Get-FileHash C:\Tools\git.7z.exe -Algorithm SHA256).Hash.ToLowerInvariant() -ne '61c3b2828a05e801c8b0f70abfd6df3d8af8c25dfd117d96aadb28f6f326f391') { throw 'Portable Git digest mismatch' }; `
    C:\Tools\7zr.exe x C:\Tools\git.7z.exe '-oC:\Program Files\Git' -y -bd -bb0; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    Remove-Item -LiteralPath C:\Tools\git.7z.exe,C:\Tools\7zr.exe,C:\Tools\node.zip -Force; `
    & 'C:\Program Files\Git\bin\bash.exe' --version; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    C:\Python\python.exe -m pip install --no-cache-dir --upgrade pip
# Use the normal Git for Windows path so launcher discovery works without PATH.
RUN $containerPath = 'C:\Python;C:\Tools\node;C:\Program Files\Git\cmd;C:\Program Files\Git\bin;C:\Program Files\Git\usr\bin;' + $env:PATH; setx /M PATH $containerPath | Out-Null; `
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
WORKDIR C:\src
COPY hermes-plugin/server/requirements.txt hermes-plugin/server/requirements-embeddings.txt hermes-plugin/server/
COPY skills/memory/scripts/requirements-training.txt skills/memory/scripts/
# Use the image's interpreter directly so Popen tracks the Python process.
# The Windows venv redirector inserts another PID between it and the tests.
RUN C:\Python\python.exe -m pip install --no-cache-dir --disable-pip-version-check 'jsonschema>=4,<5' 'pytest>=8' 'huggingface_hub>=0.30' 'sqlite-vec>=0.1.6,<1.0' -r hermes-plugin/server/requirements.txt -r hermes-plugin/server/requirements-embeddings.txt -r skills/memory/scripts/requirements-training.txt; `
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    C:\Python\python.exe -m pip check; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
COPY deepseek-plugin/package.json deepseek-plugin/package-lock.json deepseek-plugin/
COPY opencode-plugin/package.json opencode-plugin/package-lock.json opencode-plugin/
RUN npm ci --prefix deepseek-plugin --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    npm ci --prefix opencode-plugin --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
COPY . .
# Local clone checks the source gitdir separately from the worktree.
RUN git config --system --add safe.directory C:/src; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    git config --system --add safe.directory C:/src/.git; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    icacls C:\src /grant '*S-1-5-93-2-2:(OI)(CI)M' /T /C /Q | Out-Null; `
    icacls C:\npm-cache /grant '*S-1-5-93-2-2:(OI)(CI)M' /T /C /Q | Out-Null; `
    icacls C:\evidence /grant '*S-1-5-93-2-2:(OI)(CI)M' /T /C /Q | Out-Null; `
    icacls C:\t /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-93-2-2:(OI)(CI)M' /Q | Out-Null; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; `
    C:\Python\python.exe -c 'import mcp, numpy, pyarrow, pytest, sqlite_vec, tokenizers'; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
# Keep pytest and queue paths short. Private test files inherit the container
# user's access, without the broader read access inherited from the drive root.
ENV TEMP=C:\t TMP=C:\t
USER ContainerUser
CMD ["C:\\Program Files\\Git\\bin\\bash.exe", "scripts/ci/windows-container/run-model-absent.sh"]
