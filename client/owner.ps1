# PowerShell 5.1 or 7. Run locally as the vault owner.
param(
 [ValidateSet('profile_sessions','profile_lock','google_list','google_add','google_enable','google_disable','google_revoke','google_remove','overview','profile_mode','profile_pending','profile_decide','rules','answer','pause','resume','revoke','policy','add','disable','enable','list')][string]$Action='overview',
 [ValidateSet('direct','approval')][string]$Mode, [string]$Id, [string]$Answer, [ValidateSet('approved','rejected','answered')][string]$Status='answered',
 [switch]$AppendWorkflow, [string[]]$Rules, [long]$Version=-1,
 [string]$Email, [string]$Grant, [string]$Agent, [hashtable]$Policy=@{}
)
$ErrorActionPreference='Stop'
$folder=Join-Path $env:LOCALAPPDATA 'agent-channel'
$config=Get-Content -LiteralPath (Join-Path $folder 'owner.json') -Raw | ConvertFrom-Json
if($config.endpoint -notmatch '^https://[a-z0-9]+\.execute-api\.[a-z0-9-]+\.amazonaws\.com/prod$'){throw 'Unexpected endpoint'}
$secret=Get-Content -LiteralPath (Join-Path $folder 'owner.dpapi') -Raw | ConvertTo-SecureString
try {
 $auth=@{Authorization='Bearer '+[System.Net.NetworkCredential]::new('',$secret).Password}
 if($Agent){
    if($Agent -cnotmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$'){throw 'Invalid agent name'}
    if($Action -eq 'add'){$Agent=$Agent.ToLowerInvariant()}
 }
 if($Action -eq 'add'){
   if(!$Agent){throw 'Specify -Agent'}
   $member=Join-Path $folder "member-$Agent.dpapi"
   if(!(Test-Path -LiteralPath $member)){
     if((& "$PSScriptRoot/copy-token.ps1" -List) -contains $Agent){throw 'Agent already has a local credential'}
     $rng=[Security.Cryptography.RandomNumberGenerator]::Create()
     $pair=@{}
     try{
       foreach($scope in 'channel','profile'){
         $random=New-Object byte[] 32
         $rng.GetBytes($random)
         $pair[$scope]=@{$Agent=[Convert]::ToBase64String($random).TrimEnd('=').Replace('/','_').Replace('+','-')}
       }
       $cipher=($pair|ConvertTo-Json -Compress -Depth 4)|ConvertTo-SecureString -AsPlainText -Force|ConvertFrom-SecureString
       $handle=[IO.File]::Open($member,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
       try{$bytes=[Text.Encoding]::ASCII.GetBytes($cipher);$handle.Write($bytes,0,$bytes.Length)}finally{$handle.Dispose()}
     } finally {$rng.Dispose()}
   }
   $local=Get-Content -LiteralPath $member -Raw | ConvertTo-SecureString
   $pair=[System.Net.NetworkCredential]::new('',$local).Password|ConvertFrom-Json
   $hash=[Security.Cryptography.SHA256]::Create()
   $enroll=@{action='add';agent=$Agent}
   try{
     foreach($scope in 'channel','profile'){
       $raw=$pair.$scope.PSObject.Properties[$Agent].Value
       if($raw -cnotmatch '^[a-zA-Z0-9_-]{43}$'){throw 'Invalid local vault'}
       $enroll[$scope]=[BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($raw))).Replace('-','').ToLowerInvariant()
     }
   } finally {$hash.Dispose();$local.Dispose()}
 }
 $payload=switch($Action){
   'profile_sessions' {@{action=$Action}}
   'profile_lock' {@{action=$Action;id=$Id}}
   'google_list' {@{action=$Action}}
   {$_ -in 'google_add','google_disable','google_enable','google_remove','google_revoke'} {
     if(!$Email){throw 'Specify -Email'}
     @{action=$Action;email=$Email}
   }
   'add' {$enroll}
   'enable' {@{action='enable';agent=$Agent}}
   'disable' {@{action='disable';agent=$Agent}}
   'list' {@{action='list'}}
   'answer' {@{action='answer';id=$Id;answer=$Answer;status=$Status}}
   'revoke' {@{action='revoke';grant=$Grant}}
   'policy' {@{action='policy';agent=$Agent}+$Policy}
   'overview' {@{action='overview'}}
   'profile_mode' {
     if($Mode){@{action='profile_mode';mode=$Mode}}else{@{action='profile_mode'}}
   }
   'profile_pending' {@{action='profile_pending'}}
   'profile_decide' {@{action='profile_decide';id=$Id;status=$Status}}
   'rules' {
     if($AppendWorkflow){
       if($Version -lt 0 -or $PSBoundParameters.ContainsKey('Rules')){throw 'Use -Version without -Rules'}
       @{action='rules';version=$Version;append_workflow=$true}
     } elseif($PSBoundParameters.ContainsKey('Rules')){
       if($Version -lt 0){throw 'Read rules first and pass -Version'}
       @{action='rules';version=$Version;items=$Rules}
     } else {@{action='rules'}}
   }
   default {@{action='pause';paused=($Action -eq 'pause')}}
 }
 $bytes=[Text.Encoding]::UTF8.GetBytes(($payload|ConvertTo-Json -Depth 5 -Compress))
 $result=Invoke-RestMethod -Method Post -Uri ($config.endpoint+'/admin') -ContentType 'application/json; charset=utf-8' -Headers $auth -Body $bytes -MaximumRedirection 0
 $result | ConvertTo-Json -Depth 8
} finally {
 $secret.Dispose()
 $auth=$null
}
