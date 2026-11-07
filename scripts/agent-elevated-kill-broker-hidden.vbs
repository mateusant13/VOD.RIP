' Launch the elevated kill broker with NO window at all.
'
' Why this file exists (owner complaint 2026-11-07, and the manager window gate that
' names it): the task action used to be
'
'     powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File <broker>
'
' powershell.exe is a CONSOLE image (PE subsystem 3). `-WindowStyle Hidden` is applied
' by PowerShell AFTER the console host exists, so the console is still allocated, and on
' a box where Windows Terminal is the default terminal host that allocation can paint.
' wscript.exe is a GUI image (PE subsystem 2): it has no console to paint, and
' WScript.Shell.Run with window style 0 starts the broker hidden.
'
' The broker path is resolved from this script's own folder, so the task action carries
' no path at all and cannot be broken by the "(3)" in the checkout path.
Option Explicit

Dim shell, fso, here, broker, command
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

here = fso.GetParentFolderName(WScript.ScriptFullName)
broker = fso.BuildPath(here, "agent-elevated-kill-broker.ps1")

If Not fso.FileExists(broker) Then
    WScript.Echo "install-agent-elevation: broker missing at " & broker
    WScript.Quit 1
End If

command = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass " & _
          "-WindowStyle Hidden -File """ & broker & """"

' 0 = hidden window, False = do not wait for it to finish.
shell.Run command, 0, False
WScript.Quit 0
