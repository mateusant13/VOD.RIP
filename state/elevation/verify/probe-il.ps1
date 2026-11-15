$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$el = (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$il = (whoami /groups | Select-String -Pattern 'Mandatory Label|Obrigat').ToString()
@{ elevated = $el; integrity = $il.Trim(); at = (Get-Date).ToUniversalTime().ToString('o') } |
  ConvertTo-Json | Set-Content -LiteralPath (Join-Path (Split-Path -Parent $PSCommandPath) 'probe-il.json') -Encoding UTF8
