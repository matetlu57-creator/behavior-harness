$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$authRoot = Join-Path $projectRoot 'data\private\cloudsdk'
New-Item -ItemType Directory -Path $authRoot -Force | Out-Null
$items = @(Get-Item -LiteralPath $authRoot) + @(Get-ChildItem -LiteralPath $authRoot -Recurse -Force)
$userSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$systemSid = New-Object System.Security.Principal.SecurityIdentifier('S-1-5-18')
foreach ($item in $items) {
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw 'Credential directory must not contain reparse points.'
    }
}
foreach ($item in $items) {
    # Build only a DACL. Reusing Get-Acl can also commit audit/owner sections,
    # requiring SeSecurityPrivilege on a repeated run in a normal user session.
    if ($item.PSIsContainer) {
        $acl = New-Object System.Security.AccessControl.DirectorySecurity
    } else {
        $acl = New-Object System.Security.AccessControl.FileSecurity
    }
    $acl.SetAccessRuleProtection($true, $false)
    $inheritance = [System.Security.AccessControl.InheritanceFlags]::None
    if ($item.PSIsContainer) {
        $inheritance = [System.Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit'
    }
    foreach ($sid in @($userSid, $systemSid)) {
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
            $sid, 'FullControl', $inheritance, 'None', 'Allow'
        )
        $acl.AddAccessRule($rule)
    }
    if ($item.PSIsContainer) {
        [System.IO.Directory]::SetAccessControl($item.FullName, $acl)
    } else {
        [System.IO.File]::SetAccessControl($item.FullName, $acl)
    }
}
Write-Host 'Cloud credential ACL: current Windows user and SYSTEM only.'
