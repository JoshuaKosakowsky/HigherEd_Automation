$ErrorActionPreference = "Stop"

$repositoryRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$modulePath = Join-Path `
    $repositoryRoot `
    "workflows\report_filing\report_filing.psm1"
$configurationPath = Join-Path `
    $repositoryRoot `
    "config\report_filing.psd1"
$userSettingsScript = Join-Path $repositoryRoot "shared\user_settings.ps1"

Import-Module $modulePath -Force
. $userSettingsScript


function Assert-Equal {
    param(
        [Parameter(Mandatory)]
        [object]$Expected,

        [Parameter(Mandatory)]
        [object]$Actual,

        [Parameter(Mandatory)]
        [string]$Case
    )

    if ($Expected -ne $Actual) {
        throw (
            "FAILED: {0}. Expected {1}; received {2}." -f `
                $Case,
                $Expected,
                $Actual
        )
    }
}


$configuration = Get-ReportFilingConfiguration -Path $configurationPath
$testRoot = Join-Path `
    ([System.IO.Path]::GetTempPath()) `
    "HigherEdAutomationReportFilingTests_$([guid]::NewGuid().ToString('N'))"
$originalOneDriveCommercial = $env:OneDriveCommercial
$originalLocalAppData = $env:LOCALAPPDATA

try {
    New-Item -ItemType Directory -Path $testRoot -Force | Out-Null
    $env:OneDriveCommercial = $testRoot
    $env:LOCALAPPDATA = Join-Path $testRoot "LocalAppData"

    $report = @($configuration.Reports)[0]
    $sourceDate = Get-ReportSourceDate `
        -FileName "Submission_Confirmation_07_31_2026_14_05_09.pdf" `
        -Report $report
    Assert-Equal -Expected ([datetime]"2026-07-31") -Actual $sourceDate -Case "Source date"

    foreach ($invalidName in @(
        "Submission_Confirmation_02_29_2025_12_00_00.pdf",
        "Submission_Confirmation_07_31_2026_24_00_00.pdf",
        "Submission_Confirmation_07_31_2026_12_60_00.pdf",
        "Submission_Confirmation_07_31_2026_12_00_60.pdf",
        "Submission_Confirmation_7_31_2026_12_00_00.pdf",
        "Submission_Confirmation_07_31_2026.pdf",
        "Submission_Confirmation_07_31_2026_12_00_00 (1).pdf",
        "Submission_Confirmation_07_31_2026_12_00_00.pdf.crdownload",
        "Submission_Confirmation_07_31_2026_12_00_00.txt",
        "Other_07_31_2026_12_00_00.pdf"
    )) {
        $parsed = Get-ReportSourceDate -FileName $invalidName -Report $report
        Assert-Equal -Expected $true -Actual ($null -eq $parsed) -Case "Ignore $invalidName"
    }

    Assert-Equal `
        -Expected ([datetime]"2024-02-29") `
        -Actual (Get-ReportSourceDate -FileName "Submission_Confirmation_02_29_2024_00_00_00.pdf" -Report $report) `
        -Case "Leap day is valid"

    $proposal = Get-ReportDestinationProposal `
        -ReportDate $sourceDate `
        -Initials "abc" `
        -Report $report `
        -DestinationConfiguration $configuration.Destination

    Assert-Equal -Expected 2027 -Actual $proposal.FiscalYear -Case "RDC fiscal year"
    Assert-Equal -Expected "P01" -Actual $proposal.Period -Case "RDC period"
    Assert-Equal `
        -Expected "P01 - July 2026" `
        -Actual $proposal.PeriodDirectoryName `
        -Case "RDC period directory"
    Assert-Equal `
        -Expected "07-31-2026_ABC RDC.pdf" `
        -Actual $proposal.FileName `
        -Case "RDC filename"

    $expectedEnding = Join-Path `
        "FY27\P01 - July 2026" `
        "07-31-2026_ABC RDC.pdf"

    if (-not $proposal.FullPath.EndsWith($expectedEnding)) {
        throw "FAILED: RDC destination did not end with: $expectedEnding"
    }

    $expectedPath = Join-Path $testRoot (
        "GRP-Bursar Office - General\Y-Brswork\Cashier\Daily Closing\" +
        "FY27\P01 - July 2026\07-31-2026_ABC RDC.pdf"
    )
    Assert-Equal -Expected $expectedPath -Actual $proposal.FullPath -Case "Complete destination"

    $alternate = Get-ReportDestinationProposal `
        -ReportDate ([datetime]"2026-06-30") `
        -Initials " xy " `
        -Report $report `
        -DestinationConfiguration $configuration.Destination `
        -Bank2723
    Assert-Equal -Expected "06-30-2026_XY RDC 2723.pdf" -Actual $alternate.FileName -Case "Other cashier and bank"
    Assert-Equal -Expected 2026 -Actual $alternate.FiscalYear -Case "June fiscal year"
    Assert-Equal -Expected "P12" -Actual $alternate.Period -Case "June period"
    Assert-Equal -Expected "P12 - June 2026" -Actual $alternate.PeriodDirectoryName -Case "June folder"

    $jpmlbReport = @(
        $configuration.Reports |
            Where-Object { [string]$_.Id -eq "cashier_jpmlb" }
    )[0]
    $jpmlbSourceDate = Get-ReportSourceDate `
        -FileName "Transaction_Results_07_31_2026_14_05_09.csv" `
        -Report $jpmlbReport
    Assert-Equal `
        -Expected ([datetime]"2026-07-31") `
        -Actual $jpmlbSourceDate `
        -Case "JPMLB source date"

    # Only the confirmation default is backdated; source parsing stays unchanged.
    foreach ($dateCase in @(
        @{ Source = "2026-07-31"; Expected = "2026-07-30" },
        @{ Source = "2026-07-01"; Expected = "2026-06-30" },
        @{ Source = "2027-01-01"; Expected = "2026-12-31" },
        @{ Source = "2024-03-01"; Expected = "2024-02-29" },
        @{ Source = "2026-08-03"; Expected = "2026-08-02" }
    )) {
        $downloadDate = [datetime]$dateCase.Source
        Assert-Equal `
            -Expected ([datetime]$dateCase.Expected) `
            -Actual (Get-ReportDefaultDate -SourceDate $downloadDate.AddHours(14) -Report $jpmlbReport) `
            -Case "JPMLB previous calendar day for $($dateCase.Source)"
        Assert-Equal `
            -Expected $downloadDate `
            -Actual (Get-ReportDefaultDate -SourceDate $downloadDate.AddHours(14) -Report $report) `
            -Case "RDC retains download day for $($dateCase.Source)"
    }

    $backdatedProposal = Get-ReportDestinationProposal `
        -ReportDate (Get-ReportDefaultDate -SourceDate ([datetime]"2026-07-01") -Report $jpmlbReport) `
        -Report $jpmlbReport `
        -DestinationConfiguration $configuration.Destination
    Assert-Equal -Expected "JPMLB 06-30-2026.xlsx" -Actual $backdatedProposal.FileName -Case "Backdated JPMLB filename"
    Assert-Equal -Expected 2026 -Actual $backdatedProposal.FiscalYear -Case "Backdated JPMLB fiscal year"
    Assert-Equal -Expected "P12" -Actual $backdatedProposal.Period -Case "Backdated JPMLB period"

    foreach ($invalidJpmlbName in @(
        "Transaction_Results_02_29_2025_12_00_00.csv",
        "Transaction_Results_07_31_2026_24_00_00.csv",
        "Transaction_Results_07_31_2026_14_05_09 (1).csv",
        "Transaction_Results_07_31_2026_14_05_09.csv.crdownload",
        "Other_07_31_2026_14_05_09.csv"
    )) {
        $parsed = Get-ReportSourceDate `
            -FileName $invalidJpmlbName `
            -Report $jpmlbReport
        Assert-Equal `
            -Expected $true `
            -Actual ($null -eq $parsed) `
            -Case "Ignore $invalidJpmlbName"
    }

    $jpmlbProposal = Get-ReportDestinationProposal `
        -ReportDate $jpmlbSourceDate `
        -Report $jpmlbReport `
        -DestinationConfiguration $configuration.Destination
    Assert-Equal `
        -Expected "JPMLB 07-31-2026.xlsx" `
        -Actual $jpmlbProposal.FileName `
        -Case "JPMLB filename"
    Assert-Equal `
        -Expected "TransformJpmlb" `
        -Actual $jpmlbProposal.Operation `
        -Case "JPMLB operation"

    $expectedJpmlbPath = Join-Path $testRoot (
        "GRP-Bursar Office - General\Y-Brswork\Cashier\Payments\" +
        "FY27\P01 - July 2026\JPMLB 07-31-2026.xlsx"
    )
    Assert-Equal `
        -Expected $expectedJpmlbPath `
        -Actual $jpmlbProposal.FullPath `
        -Case "JPMLB complete destination"

    Save-AutomationUserSettings `
        -DisplayName "Synthetic Cashier" `
        -Initials "sc" |
        Out-Null
    $userSettings = Read-AutomationUserSettings

    Assert-Equal `
        -Expected "Synthetic Cashier" `
        -Actual $userSettings.DisplayName `
        -Case "Saved display name"
    Assert-Equal `
        -Expected "SC" `
        -Actual $userSettings.Initials `
        -Case "Normalized initials"

    $invalidInitialsRejected = $false

    try {
        Test-AutomationUserSettingsValue `
            -DisplayName "Synthetic Cashier" `
            -Initials "S C"
    }
    catch {
        $invalidInitialsRejected = $true
    }

    Assert-Equal `
        -Expected $true `
        -Actual $invalidInitialsRejected `
        -Case "Initials containing spaces are rejected"

    Assert-Equal -Expected 30 -Actual $configuration.Watcher.RecoveryScanIntervalSeconds -Case "Recovery interval"
    $testConfig = Join-Path $testRoot "watcher.psd1"
    $withoutInterval = Get-Content -LiteralPath $configurationPath |
        Where-Object { $_ -notmatch 'RecoveryScanIntervalSeconds' }
    $withoutInterval | Set-Content -LiteralPath $testConfig
    $legacy = Get-ReportFilingConfiguration -Path $testConfig
    Assert-Equal -Expected 30 -Actual $legacy.Watcher.RecoveryScanIntervalSeconds -Case "Legacy configuration"
    (Get-Content -LiteralPath $configurationPath) -replace 'RecoveryScanIntervalSeconds\s*= 30', 'RecoveryScanIntervalSeconds = 0' |
        Set-Content -LiteralPath $testConfig
    try {
        Get-ReportFilingConfiguration -Path $testConfig | Out-Null
        throw "Accepted a zero recovery interval."
    }
    catch {
        if ($_.Exception.Message -notmatch 'RecoveryScanIntervalSeconds') { throw }
    }

    # Run the actual queue and filesystem checks with a simulated clock and no Windows UI.
    & (Get-Module report_filing) {
        param($Root, $Config, $Settings)

        $downloads = Join-Path $Root "Downloads"
        New-Item -ItemType Directory -Path $downloads | Out-Null
        $csv = Join-Path $downloads "Transaction_Results_07_31_2026_14_05_09.csv"
        $pdf = Join-Path $downloads "Submission_Confirmation_07_31_2026_14_05_09.pdf"
        $output = Join-Path $Root "confirmed.pdf"
        $prompts = [Collections.Generic.List[string]]::new()
        $messages = [Collections.Generic.List[string]]::new()
        $queue = New-ReportFilingQueue

        function Show-ReportFilingConfirmation {
            param($File, $Report, $DestinationConfiguration, $UserSettings, $ReportDate)
            $prompts.Add($File.FullName)
            if ($File.Name -eq "Submission_Confirmation_07_31_2026_15_05_09.pdf") {
                return [pscustomobject]@{ Action = "Confirm"; Proposal = @{ FullPath = $output } }
            }
            return [pscustomobject]@{ Action = "Cancel" }
        }

        function Show-ReportFilingMessage {
            param($Title, $Icon, $Message)
            $messages.Add($Title)
        }

        function Invoke-TestScan {
            Invoke-ExistingReportFilingCandidates -DownloadsDirectory $downloads `
                -Configuration $Config -Queue $queue -Source "recovery scan"
        }

        function Invoke-TestChecks([datetime]$Start) {
            foreach ($second in 0..3) {
                Invoke-PendingReportChecks -Queue $queue -Configuration $Config `
                    -UserSettings $Settings -Now $Start.AddSeconds($second)
            }
        }

        [IO.File]::WriteAllText($csv, "synthetic")
        [IO.File]::WriteAllText($pdf, "%PDF-1.4 synthetic")
        $lock = [IO.File]::Open($csv, "Open", "Read", "None")
        try {
            Add-ReportFilingCandidate -Path $csv -Configuration $Config -Queue $queue -Source "Created"
            Add-ReportFilingCandidate -Path $pdf -Configuration $Config -Queue $queue -Source "Renamed"
            Invoke-TestScan
            if ($queue.Pending.Count -ne 2) { throw "Duplicate events must share a readiness check." }
            $now = [datetime]::UtcNow
            Invoke-TestChecks $now
            if ($prompts.Count -ne 1 -or $prompts[0] -ne $pdf) {
                throw "A locked CSV must not block or duplicate the RDC prompt."
            }
            Invoke-TestChecks $now.AddSeconds(120)
            if (-not $queue.Pending[$csv].TimedOut) { throw "Lock timeout lost the CSV." }
        }
        finally {
            $lock.Dispose()
        }

        Invoke-TestChecks $now.AddSeconds(150)
        if ($prompts.Count -ne 2 -or $prompts[1] -ne $csv) {
            throw "An unlocked CSV must recover without another event."
        }

        Invoke-TestScan
        Add-ReportFilingCandidate -Path $csv -Configuration $Config -Queue $queue -Source "Renamed"
        if ($queue.Pending.Count -ne 0) { throw "Unchanged reports were queued again." }
        $queue = New-ReportFilingQueue
        Invoke-TestScan
        Invoke-TestChecks ([datetime]::UtcNow)
        if ($prompts.Count -ne 2) { throw "Cancellations did not survive a restart." }

        # Preserve size and timestamp to verify the hash participates in duplicate detection.
        $modified = [IO.File]::GetLastWriteTimeUtc($csv)
        [IO.File]::WriteAllText($csv, "different")
        [IO.File]::SetLastWriteTimeUtc($csv, $modified)
        Invoke-TestScan
        Invoke-TestChecks ([datetime]::UtcNow)
        if ($prompts.Count -ne 3 -or $prompts[2] -ne $csv) { throw "Missed changed CSV." }

        $late = Join-Path $downloads "Transaction_Results_07_31_2026_15_05_09.csv"
        $old = Join-Path $downloads "Transaction_Results_07_31_2026_16_05_09.csv"
        [IO.File]::WriteAllText($late, "")
        [IO.File]::WriteAllText($old, "old")
        [IO.File]::SetLastWriteTimeUtc($old, [datetime]::UtcNow.AddDays(-8))
        [IO.File]::WriteAllText(($csv -replace '\.csv$', ' (1).csv'), "duplicate")
        [IO.File]::WriteAllText("$csv.crdownload", "partial")
        Invoke-TestScan
        if ($queue.Pending.Count -ne 1) { throw "Recovery scan accepted an ineligible file." }
        $now = [datetime]::UtcNow
        Invoke-TestChecks $now.AddSeconds(120)
        [IO.File]::WriteAllText($late, "finished")
        Invoke-TestChecks $now.AddSeconds(150)
        if ($prompts.Count -ne 4 -or $prompts[3] -ne $late) { throw "Late write was missed." }

        $invalid = Join-Path $downloads "Submission_Confirmation_07_31_2026_15_05_09.pdf"
        [IO.File]::WriteAllText($invalid, "invalid")
        Invoke-TestScan
        Invoke-TestChecks ([datetime]::UtcNow)
        Invoke-TestScan
        if ($queue.Pending.Count -or $messages.Count -ne 1 -or $prompts.Count -ne 4) {
            throw "An invalid PDF must show just one warning and no confirmation."
        }
        [IO.File]::WriteAllText($invalid, "%PDF-1.4 replacement")
        Invoke-TestScan
        Invoke-TestChecks ([datetime]::UtcNow)
        if ($prompts.Count -ne 5 -or (Test-Path -LiteralPath $invalid) -or
            [IO.File]::ReadAllText($output) -ne "%PDF-1.4 replacement") {
            throw "Corrected RDC file was not verified and moved."
        }

        # An existing destination must preserve both files and avoid a recurring error dialog.
        [IO.File]::WriteAllText($invalid, "%PDF-1.4 another download")
        Invoke-TestScan
        Invoke-TestChecks ([datetime]::UtcNow)
        Invoke-TestScan
        if ($queue.Pending.Count -or $prompts.Count -ne 6 -or
            $messages[-1] -ne "File Was Not Moved" -or
            [IO.File]::ReadAllText($invalid) -ne "%PDF-1.4 another download" -or
            [IO.File]::ReadAllText($output) -ne "%PDF-1.4 replacement") {
            throw "Failed filing must preserve the source and destination without repeating."
        }

        # A same-size rewrite must restart the stability window. Rapid events do
        # not substitute for samples a full second apart.
        [IO.File]::WriteAllText($late, "revision")
        Invoke-TestScan
        $now = [datetime]::UtcNow
        foreach ($second in 0, 1, 2) {
            Invoke-PendingReportChecks -Queue $queue -Configuration $Config `
                -UserSettings $Settings -Now $now.AddSeconds($second)
        }
        [IO.File]::SetLastWriteTimeUtc($late, $now.AddSeconds(3))
        foreach ($second in 3, 3, 3, 4, 5) {
            Invoke-PendingReportChecks -Queue $queue -Configuration $Config `
                -UserSettings $Settings -Now $now.AddSeconds($second)
        }
        if ($prompts.Count -ne 6) { throw "Prompt before three stable intervals." }
        Invoke-PendingReportChecks -Queue $queue -Configuration $Config `
            -UserSettings $Settings -Now $now.AddSeconds(6)
        if ($prompts.Count -ne 7 -or $prompts[-1] -ne $late) { throw "Stable revision was missed." }

        $log = Get-Content -LiteralPath (Join-Path (Get-ReportFilingLocalDirectory) "report-filing.log") -Raw
        foreach ($entry in @("Detected via recovery scan", "did not become ready", "Ready after retry",
                              "Opening confirmation", "Skipped unchanged cancellation")) {
            if (-not $log.Contains($entry)) { throw "Missing watcher diagnostic $entry." }
        }
        if ($log.Contains("synthetic")) { throw "Report contents leaked to the log." }
    } $testRoot $configuration $userSettings
}
finally {
    if ($null -eq $originalOneDriveCommercial) {
        Remove-Item Env:OneDriveCommercial -ErrorAction SilentlyContinue
    }
    else {
        $env:OneDriveCommercial = $originalOneDriveCommercial
    }

    if ($null -eq $originalLocalAppData) {
        Remove-Item Env:LOCALAPPDATA -ErrorAction SilentlyContinue
    }
    else {
        $env:LOCALAPPDATA = $originalLocalAppData
    }

    if (Test-Path -LiteralPath $testRoot -PathType Container) {
        Remove-Item -LiteralPath $testRoot -Recurse -Force
    }
}

Write-Host "Report-filing tests passed." -ForegroundColor Green
