# Windows PowerShell 5.1 or 7. Resolve names from DPAPI without printing credentials.
param(
  [Parameter(Mandatory,ParameterSetName='Get')][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$')][string]$Agent,
  [ValidateSet('channel','profile')][string]$Scope='channel',
  [switch]$CheckOnly,
  [Parameter(Mandatory,ParameterSetName='List')][switch]$List
)
$ErrorActionPreference='Stop'
$folder=Join-Path $env:LOCALAPPDATA 'agent-channel'
$names=@()
foreach($vault in (Get-ChildItem -LiteralPath $folder -File -Filter '*.dpapi' | Where-Object {$_.Name -like 'agent-channel-*.dpapi' -or $_.Name -like 'member-*.dpapi'})){
  $secure=Get-Content -Raw -LiteralPath $vault.FullName | ConvertTo-SecureString
  try {
    $map=[System.Net.NetworkCredential]::new('', $secure).Password | ConvertFrom-Json
    $names+=@($map.$Scope.PSObject.Properties.Name)
    if(!$List -and $map.$Scope.PSObject.Properties[$Agent]){
      if($valueFound){throw 'Multiple local records for this agent.'}
      $valueFound=$map.$Scope.PSObject.Properties[$Agent].Value
    }
  } finally { $secure.Dispose();$map=$null }
}
if($List){$names | Sort-Object -Unique;return}
if(!$valueFound){throw "Unknown local agent. Available: $($names -join ', '). To enroll: owner.ps1 add -Agent $Agent"}
if($valueFound -cnotmatch '^[a-zA-Z0-9_-]{43}$'){throw 'Unavailable credential'}
if($CheckOnly){Write-Output 'Available';return}
Set-Clipboard -Value $valueFound
Write-Host "Copied $Agent / $Scope. Clear your clipboard after use."
