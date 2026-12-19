# Windows only. First install. Keep the owner key separate from agent credentials.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if ($env:OS -ne "Windows_NT") { throw "Use bash deploy.sh on Linux or macOS." }
$Region = if ($env:AWS_REGION) { $env:AWS_REGION } else { "us-east-1" }
if (!$env:AGENTS) { $env:AGENTS = "alpha beta" }
$folder=Join-Path $env:LOCALAPPDATA 'agent-channel'
foreach($file in 'owner.dpapi','owner.json','agent-channel-initial.dpapi'){
  if(Test-Path -LiteralPath (Join-Path $folder $file)){throw "Owner vault exists. See upgrade instructions."}
}
aws sts get-caller-identity --region $Region | Out-Null
if ($LASTEXITCODE) { throw "AWS identity check failed" }
$line = python client/first_install.py $Region
if ($LASTEXITCODE -or !$line) { throw "Initial deployment preflight failed" }
$hashes,$adminHash,$admin,$tokens = $line -split ' '
$map=@{channel=@{};profile=@{}}
foreach($entry in $tokens){
  $scope,$name,$value = $entry -split '[:=]',3
  $map[$scope][$name]=$value
}
sam build --region $Region
if ($LASTEXITCODE) { throw "SAM build failed" }
$params=@("AuthMode=Legacy", "TokenHashes=$hashes","AdminHash=$adminHash")
if($env:OAUTH_REDIRECTS){ $params+="OAuthRedirects=$env:OAUTH_REDIRECTS" }
sam deploy --region $Region --stack-name agent-channel --resolve-s3 --capabilities CAPABILITY_IAM --parameter-overrides $params
if ($LASTEXITCODE) { throw "SAM deploy failed" }

New-Item -ItemType Directory -Force -Path $folder | Out-Null
function Save-ChannelVault([string]$file,[string]$value) {
  $cipher=$value | ConvertTo-SecureString -AsPlainText -Force | ConvertFrom-SecureString
  $handle=[IO.File]::Open((Join-Path $folder $file), 'CreateNew', 'Write', 'None')
  try{$bytes=[Text.Encoding]::ASCII.GetBytes($cipher);$handle.Write($bytes,0,$bytes.Length)}finally{$handle.Dispose()}
}
Save-ChannelVault 'owner.dpapi' $admin
Save-ChannelVault 'agent-channel-initial.dpapi' ($map | ConvertTo-Json -Depth 4 -Compress)
$endpoint=aws cloudformation describe-stacks --region $Region --stack-name agent-channel --query "Stacks[0].Outputs[?OutputKey=='HttpEndpoint'].OutputValue" --output text
if($LASTEXITCODE -or $endpoint -notmatch '^https://[a-z0-9]+\.execute-api\.[a-z0-9-]+\.amazonaws\.com/prod$'){throw 'Check stack HttpEndpoint and configure owner.json.'}
@{endpoint=$endpoint} |ConvertTo-Json |Set-Content -LiteralPath (Join-Path $folder 'owner.json') -Encoding ascii
Write-Host "Channel MCP: $endpoint/mcp"
Write-Host "Owner and agent credentials saved in your local encrypted Windows vault."
