$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3 server.py
        if ($LASTEXITCODE -ne 0) { throw "RouterGuard exited with code $LASTEXITCODE." }
    }
    elseif (Get-Command python -ErrorAction SilentlyContinue) {
        & python server.py
        if ($LASTEXITCODE -ne 0) { throw "RouterGuard exited with code $LASTEXITCODE." }
    }
    else {
        throw 'Python was not found. Install Python 3 and enable the py launcher, then try again.'
    }
}
finally {
    Pop-Location
}
