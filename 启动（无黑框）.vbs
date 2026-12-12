' 评论区管家 —— 双击这个文件启动，全程没有黑色控制台窗口。
' 找不到 pythonw 的，把下面 PythonW 改成你的 pythonw.exe 完整路径。
Option Explicit

Dim fso, sh, base, pyw, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

base = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = base

If Not fso.FileExists(base & "\run.py") Then
    MsgBox "没找到 run.py，请把这个 vbs 放在程序目录里。", 16, "启动失败"
    WScript.Quit 1
End If

' 依次试：PATH 里的 pythonw → pyw 启动器 → 常见安装位置
Dim candidates(3)
candidates(0) = "pythonw.exe"
candidates(1) = "pyw.exe"
candidates(2) = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe")
candidates(3) = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe")

For Each pyw In candidates
    On Error Resume Next
    cmd = """" & pyw & """ """ & base & "\run.py"""
    sh.Run cmd, 0, False
    If Err.Number = 0 Then
        WScript.Quit 0
    End If
    Err.Clear
    On Error GoTo 0
Next

MsgBox "没找到 pythonw.exe。" & vbCrLf & vbCrLf & _
       "请确认装过 Python 3.10+，或用「python run.py」手动启动看报错。", 16, "启动失败"
