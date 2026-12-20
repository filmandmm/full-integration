' Runs a .bat from this folder without showing a window, and passes its exit code on to Task Scheduler.
' Use:  wscript.exe //B //Nologo windows-hidden.vbs windows-watchdog.bat
Dim folder
folder = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
WScript.Quit CreateObject("WScript.Shell").Run("""" & folder & "\" & WScript.Arguments(0) & """", 0, True)
