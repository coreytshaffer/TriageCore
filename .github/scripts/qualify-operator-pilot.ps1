# GitHub-hosted Windows qualification for the CR-154 per-account pilot.
[CmdletBinding()]
param(
    [switch]$AsOperator,
    [string]$JobRoot,
    [string]$Checkout,
    [string]$ExpectedSid,
    [string]$GitExe,
    [string]$Revision
)
$ErrorActionPreference = 'Stop'

if ($AsOperator) {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    if ($identity.User.Value -ne $ExpectedSid -or $identity.Owner.Value -ne $ExpectedSid -or
        $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Qualification requires the designated standard account with TokenOwner equal to TokenUser.'
    }

    $env:VIRTUAL_ENV = Join-Path $JobRoot 'venv'
    $bin = Join-Path $env:VIRTUAL_ENV 'Scripts'
    $python = Join-Path $bin 'python.exe'
    $env:PATH = "$bin;$(Split-Path -Parent $GitExe);$env:PATH"
    $env:PYTHONNOUSERSITE = '1'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:TEMP = $env:TMP = $env:TMPDIR = Join-Path $JobRoot 'scratch'
    $env:GIT_CONFIG_COUNT = '1'
    $env:GIT_CONFIG_KEY_0 = 'safe.directory'
    $env:GIT_CONFIG_VALUE_0 = $Checkout.Replace('\', '/')
    $env:GITHUB_SHA = $Revision
    Set-Location -LiteralPath $Checkout
    $actual = & $GitExe --no-optional-locks rev-parse HEAD
    if ($LASTEXITCODE -ne 0 -or $actual -ne $Revision) { throw 'Qualification checkout mismatch.' }

    & (Join-Path $bin 'tc.exe') mediated replace --help
    if ($LASTEXITCODE -ne 0) { throw 'Installed pilot CLI failed.' }

    $modules = @('test_operator_pilot_profile', 'test_operator_replacement',
                 'test_operator_replacement_assurance', 'test_operator_replacement_cli')
    $files = @($modules | ForEach-Object { "tests/$_.py" })
    $xml = Join-Path $env:TEMP 'operator-pilot.xml'
    & $python -m pytest -q -p no:cacheprovider @files "--junitxml=$xml"
    $testExit = $LASTEXITCODE

    # Generate the separate bounded report even if a mandatory pytest case failed.
    & $python -m assurance.operator_replacement --output (Join-Path $JobRoot 'output/report')
    if ($LASTEXITCODE -ne 0) { throw 'Native replacement report failed qualification.' }
    if ($testExit -ne 0) { throw 'Mandatory pilot tests failed.' }

    [xml]$report = Get-Content -Raw -LiteralPath $xml
    $cases = @($report.SelectNodes('//testcase'))
    $seen = @($cases | ForEach-Object { ($_.classname -split '\.')[-1] } | Sort-Object -Unique)
    if ((Compare-Object $modules $seen) -or $report.SelectSingleNode('//testcase/skipped') -or
        -not $report.SelectSingleNode("//testcase[@name='test_native_operator_qualification']")) {
        throw 'The four mandatory Windows modules and process race must run with zero skips.'
    }
    Write-Output "Qualified $($cases.Count) cases from all four mandatory pilot modules."
    return
}

if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or
    $env:RUNNER_OS -ne 'Windows') {
    throw 'Disposable account provisioning is restricted to the GitHub-hosted Windows job.'
}
$Checkout = (Resolve-Path -LiteralPath $env:GITHUB_WORKSPACE).Path
$JobRoot = Join-Path $env:RUNNER_TEMP 'operator-replacement-job'
if (Test-Path -LiteralPath $JobRoot) { throw 'Expected a new job-local qualification directory.' }
$null = New-Item -ItemType Directory -Path $JobRoot
$binPython = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$GitExe = (Get-Command git.exe -CommandType Application | Select-Object -First 1).Source
$venv = Join-Path $JobRoot 'venv'
& $binPython -m venv $venv
if ($LASTEXITCODE -ne 0) { throw 'Could not create the qualification environment.' }
& (Join-Path $venv 'Scripts/python.exe') -m pip install -e "$Checkout[dev,authz]"
if ($LASTEXITCODE -ne 0) { throw 'Could not install the qualification dependencies.' }

$name = 'tcpilot' + [guid]::NewGuid().ToString('N').Substring(0, 10)
$password = ConvertTo-SecureString ('Aa1!' + [Convert]::ToBase64String(
    [Security.Cryptography.RandomNumberGenerator]::GetBytes(32))) -AsPlainText -Force
$account = New-LocalUser -Name $name -Password $password -Description 'Disposable TC qualification'
try {
    $sid = $account.SID.Value
    $users = Get-LocalGroup -SID 'S-1-5-32-545'
    if ($sid -notin @(Get-LocalGroupMember -Group $users | ForEach-Object { $_.SID.Value })) {
        Add-LocalGroupMember -Group $users -Member $account
    }
    foreach ($path in @($Checkout, (Split-Path -Parent $binPython), $JobRoot)) {
        & icacls.exe $path /grant "*${sid}:(OI)(CI)RX" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not grant the qualification account read access.' }
    }
    foreach ($leaf in @('scratch', 'output')) {
        $path = (New-Item -ItemType Directory -Path (Join-Path $JobRoot $leaf)).FullName
        # Fixture preparation manages DACLs and ownership only inside scratch.
        $rights = if ($leaf -eq 'scratch') { 'F' } else { 'M' }
        & icacls.exe $path /grant "*${sid}:(OI)(CI)$rights" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not grant job-local output access.' }
    }
    $argsForChild = @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', ('"{0}"' -f $PSCommandPath),
                      '-AsOperator', '-JobRoot', ('"{0}"' -f $JobRoot), '-Checkout', ('"{0}"' -f $Checkout),
                      '-ExpectedSid', $sid, '-GitExe', ('"{0}"' -f $GitExe), '-Revision', $env:GITHUB_SHA)
    $credential = [pscredential]::new("$env:COMPUTERNAME\$name", $password)
    $stdout = Join-Path $JobRoot 'tests.stdout'
    $stderr = Join-Path $JobRoot 'tests.stderr'
    $child = Start-Process -FilePath (Join-Path $PSHOME 'pwsh.exe') -ArgumentList $argsForChild `
        -Credential $credential -LoadUserProfile -UseNewEnvironment -WorkingDirectory $Checkout `
        -WindowStyle Hidden -Wait -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    Get-Content -LiteralPath $stdout
    Get-Content -LiteralPath $stderr
    if ($child.ExitCode -ne 0) { throw "Standard-user qualification exited $($child.ExitCode)." }
} finally {
    Remove-LocalUser -SID $account.SID
    $password.Dispose()
}
