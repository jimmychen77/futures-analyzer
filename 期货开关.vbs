' futures-analyzer toggle (port 8300)
' click once: start hidden + open browser; click again: stop
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
tmp = sh.ExpandEnvironmentStrings("%TEMP%") & "\fa_state.txt"
If fso.FileExists(tmp) Then fso.DeleteFile(tmp)

detect = "powershell -NoProfile -Command ""if (Get-NetTCPConnection -LocalPort 8300 -State Listen -ErrorAction SilentlyContinue) { 'on' | Out-File -Encoding ascii " & tmp & " } else { 'off' | Out-File -Encoding ascii " & tmp & " }"""
sh.Run detect, 0, True
state = ""
If fso.FileExists(tmp) Then state = LCase(fso.OpenTextFile(tmp).ReadLine)

If state = "on" Then
  stopCmd = "powershell -NoProfile -Command ""Get-NetTCPConnection -LocalPort 8300 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }"""
  sh.Run stopCmd, 0, True
  MsgBox "futures-analyzer STOPPED", 64, "FA toggle"
Else
  proj = fso.GetParentFolderName(WScript.ScriptFullName)
  ' --- portable interpreter detection, shared with start.bat / guardian.bat ---
  sh.CurrentDirectory = proj
  py = ""
  deps = ""
  Set oe = sh.Exec("cmd /c find_python.bat")
  res = oe.StdOut.ReadAll
  res = Replace(Replace(Replace(res, vbCrLf, ""), vbCr, ""), vbLf, "")
  parts = Split(res, "|")
  If UBound(parts) >= 0 Then py = Trim(parts(0))
  If UBound(parts) >= 1 Then deps = Trim(parts(1))

  If py = "" Or py = "none" Then
    MsgBox "No Python interpreter found." & vbCrLf & vbCrLf & "Install Python 3.10+ (64-bit), make sure it is on PATH," & vbCrLf & "then click this toggle again.", 48, "FA toggle"
  ElseIf deps <> "ok" Then
    MsgBox "Python found:" & vbCrLf & py & vbCrLf & vbCrLf & "Required packages are missing. Run this once:" & vbCrLf & vbCrLf & """" & py & """ -m pip install -r """ & proj & "\requirements.txt""" & vbCrLf & vbCrLf & "then click this toggle again.", 48, "FA toggle"
  Else
    startCmd = "powershell -NoProfile -Command ""Set-Location '" & proj & "'; Start-Process -FilePath '" & py & "' -ArgumentList 'app.py' -WindowStyle Hidden"""
    sh.Run startCmd, 0, True
    ready = False
    For i = 1 To 20
      WScript.Sleep 1000
      If fso.FileExists(tmp) Then fso.DeleteFile(tmp)
      sh.Run detect, 0, True
      If fso.FileExists(tmp) Then
        If LCase(fso.OpenTextFile(tmp).ReadLine) = "on" Then
          ready = True
          Exit For
        End If
      End If
    Next
    If ready Then
      sh.Run "http://127.0.0.1:8300"
      MsgBox "futures-analyzer STARTED" & vbCrLf & "http://127.0.0.1:8300", 64, "FA toggle"
    Else
      MsgBox "started, but port 8300 not ready in 20s" & vbCrLf & "check service or run start.bat to see errors", 48, "FA toggle"
    End If
  End If
End If
