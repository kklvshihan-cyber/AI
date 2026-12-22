<#
.SYNOPSIS
    Zero-dependency PowerShell DingTalk Webhook sender for daily AI & SaaS deals reports.
.DESCRIPTION
    Reads WEBHOOK_URL (and optional DINGTALK_SECRET) from the project's .env file or environment
    variables, formats the Markdown report, and posts it to DingTalk custom robot Webhook.
    Supports both "Custom Keyword" (e.g. "优惠") and "Sign (SEC...)" security modes.
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$ReportPath,

    [string]$EnvFile = "",

    [string]$Title = "",

    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

# 1. Load .env values (only fill missing environment variables)
$ProjectRoot = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($EnvFile)) {
    $EnvFile = Join-Path $ProjectRoot ".env"
}

function Load-DotEnv([string]$Path) {
    $map = @{}
    if (-not (Test-Path -LiteralPath $Path)) {
        return $map
    }
    foreach ($line in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $trimmed = $line.Trim()
        if ([string]::IsNullOrWhiteSpace($trimmed) -or $trimmed.StartsWith("#")) {
            continue
        }
        $eqIndex = $trimmed.IndexOf("=")
        if ($eqIndex -lt 1) {
            continue
        }
        $key = $trimmed.Substring(0, $eqIndex).Trim()
        $val = $trimmed.Substring($eqIndex + 1).Trim()
        if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
            if ($val.Length -ge 2) {
                $val = $val.Substring(1, $val.Length - 2)
            }
        }
        $map[$key] = $val
    }
    return $map
}

$dotEnv = Load-DotEnv $EnvFile

$webhookUrl = $env:WEBHOOK_URL
if ([string]::IsNullOrWhiteSpace($webhookUrl) -and $dotEnv.ContainsKey("WEBHOOK_URL")) {
    $webhookUrl = $dotEnv["WEBHOOK_URL"]
}

$dingtalkSecret = $env:DINGTALK_SECRET
if ([string]::IsNullOrWhiteSpace($dingtalkSecret) -and $dotEnv.ContainsKey("DINGTALK_SECRET")) {
    $dingtalkSecret = $dotEnv["DINGTALK_SECRET"]
}

if (-not (Test-Path -LiteralPath $ReportPath)) {
    Write-Error "Report file not found: $ReportPath"
    exit 1
}

$resolvedReportPath = (Resolve-Path -LiteralPath $ReportPath).Path
[string]$content = [System.IO.File]::ReadAllText($resolvedReportPath, [System.Text.Encoding]::UTF8)
if ([string]::IsNullOrWhiteSpace($content)) {
    Write-Output "Report file is empty; skipping DingTalk push."
    exit 0
}

$dateTag = [System.IO.Path]::GetFileNameWithoutExtension($resolvedReportPath)
if ([string]::IsNullOrWhiteSpace($Title)) {
    [string]$Title = "AI & SaaS 每日优惠日报 ($dateTag)"
}

# DingTalk markdown limit safety (~18,000 chars, keep concise under 12,000)
if ($content.Length -gt 12000) {
    [string]$content = $content.Substring(0, 11900) + "`n`n...（内容较长，完整版请查看本地报告：$resolvedReportPath）"
}

# Build signed URL if DINGTALK_SECRET is provided
$targetUrl = $webhookUrl
if (-not [string]::IsNullOrWhiteSpace($targetUrl) -and -not [string]::IsNullOrWhiteSpace($dingtalkSecret)) {
    $ts = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds().ToString()
    $stringToSign = "$ts`n$dingtalkSecret"
    $hmac = New-Object System.Security.Cryptography.HMACSHA256
    $hmac.Key = [System.Text.Encoding]::UTF8.GetBytes($dingtalkSecret)
    $hashBytes = $hmac.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($stringToSign))
    $sign = [System.Uri]::EscapeDataString([Convert]::ToBase64String($hashBytes))
    $sep = if ($targetUrl.Contains("?")) { "&" } else { "?" }
    $targetUrl = "${targetUrl}${sep}timestamp=${ts}&sign=${sign}"
}

$payloadObj = @{
    msgtype  = "markdown"
    markdown = @{
        title = $Title
        text  = $content
    }
}
$jsonBody = $payloadObj | ConvertTo-Json -Depth 5 -Compress

if ($DryRun) {
    $hasUrl = -not [string]::IsNullOrWhiteSpace($webhookUrl)
    $hasSecret = -not [string]::IsNullOrWhiteSpace($dingtalkSecret)
    Write-Output "[DRY-RUN] DingTalk push ready | Title=$Title | WebhookConfigured=$hasUrl | SecretConfigured=$hasSecret | BodyChars=$($jsonBody.Length)"
    exit 0
}

if ([string]::IsNullOrWhiteSpace($targetUrl)) {
    Write-Warning "WEBHOOK_URL is not configured in $EnvFile or environment variables; skipping DingTalk push."
    exit 0
}

$utf8Bytes = [System.Text.Encoding]::UTF8.GetBytes($jsonBody)
$response = Invoke-RestMethod -Uri $targetUrl -Method Post -ContentType "application/json; charset=utf-8" -Body $utf8Bytes -TimeoutSec 20

if ($null -ne $response -and $null -ne $response.errcode -and [int]$response.errcode -ne 0) {
    Write-Error "DingTalk API returned error: $($response | ConvertTo-Json -Compress)"
    exit 1
}

Write-Output "DingTalk push succeeded for $ReportPath."
