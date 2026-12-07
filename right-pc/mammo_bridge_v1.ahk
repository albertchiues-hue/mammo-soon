; Mammo Soon - AutoHotkey v1.1 Bridge (Right PC)
; 監聽來自左邊 Workstation (透過 Wormhole 共用剪貼簿) 的結構化病灶資料，
; 收到時顯示提示，按 F8 自動切換至「乳房X光攝影檢查報告」瀏覽器視窗並貼上 (Ctrl+V)。

#NoEnv
#SingleInstance Force
SetWorkingDir %A_ScriptDir%
SetTitleMatchMode, 2

global g_LastPayload := ""

OnClipboardChange("CheckMammoClipboard")

TrayTip, Mammo Soon Bridge (v1), 已啟動剪貼簿監聽。收到工作站資料後按 F8 自動填入報告頁。, 4, 1
return

CheckMammoClipboard(Type) {
    if (Type != 1)
        return
    clip := Clipboard
    if (SubStr(clip, 1, 16) = "MAMMO_HELPER_V1:") {
        if (clip = g_LastPayload)
            return
        g_LastPayload := clip
        StrReplace(clip, """type"":", , count)
        if (count < 1)
            count := 1
        ToolTip, % "收到工作站 " . count . " 筆乳攝病灶！按 F8 自動填入報告頁"
        SetTimer, HideMammoTip, -4000
    }
}

HideMammoTip:
    ToolTip
return

F8::
    clip := Clipboard
    if (SubStr(clip, 1, 16) != "MAMMO_HELPER_V1:") {
        ToolTip, 目前剪貼簿沒有工作站病灶資料 (MAMMO_HELPER_V1)
        SetTimer, HideMammoTip, -2500
        return
    }

    target := ""
    if WinExist("乳房X光攝影檢查報告") {
        target := "乳房X光攝影檢查報告"
    } else if WinExist("mammo.html") {
        target := "mammo.html"
    }

    if (target = "") {
        ToolTip, 找不到「乳房X光攝影檢查報告」視窗，請先在瀏覽器開啟報告頁。
        SetTimer, HideMammoTip, -3500
        return
    }

    WinActivate, %target%
    WinWaitActive, %target%, , 1
    Sleep, 120
    Send, ^v
return
