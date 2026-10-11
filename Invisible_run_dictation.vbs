Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)

' Esecuzione 100% invisibile tramite pythonw.exe (zero finestre, zero console, zero flash a video)
pythonExe = scriptDir & "\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(pythonExe) Then
    pythonExe = scriptDir & "\.venv\Scripts\python.exe"
End If

scriptFile = scriptDir & "\whisper_dictation.py"
WshShell.CurrentDirectory = scriptDir
WshShell.Run chr(34) & pythonExe & chr(34) & " " & chr(34) & scriptFile & chr(34), 0, False

Set WshShell = Nothing
Set fso = Nothing
