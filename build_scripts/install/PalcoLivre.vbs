' Palco Livre: abre o programa sem janela de terminal.
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & dir & "\launch.ps1"""
CreateObject("WScript.Shell").Run cmd, 0, False
