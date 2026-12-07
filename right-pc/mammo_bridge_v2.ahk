; Mammo Soon - AutoHotkey v2 Bridge (Right PC)
#Requires AutoHotkey v2.0
#SingleInstance Force

global g_LastPayload := ""

OnClipboardChange(CheckMammoClipboard)
TrayTip("已啟動剪貼簿監聽。收到工作站資料後按 F8 自動填入報告頁。", "Mammo Soon Bridge (v2)")

CheckMammoClipboard(DataType) {
    global g_LastPayload
    if (DataType != 1)
        return
    clip := A_Clipboard
    if (SubStr(clip, 1, 16) = "MAMMO_HELPER_V1:") {
        if (clip = g_LastPayload)
            return
        g_LastPayload := clip
        StrReplace(clip, '"type":', "", , &count)
        if (count < 1)
            count := 1
        ToolTip("收到工作站 " . count . " 筆乳攝病灶！按 F8 自動填入報告頁")
        SetTimer(() => ToolTip(), -4000)
    }
}

F8:: {
    SetTitleMatchMode(2)
    clip := A_Clipboard
    if (SubStr(clip, 1, 16) != "MAMMO_HELPER_V1:") {
        ToolTip("目前剪貼簿沒有工作站病灶資料 (MAMMO_HELPER_V1)")
        SetTimer(() => ToolTip(), -2500)
        return
    }

    target := ""
    if WinExist("乳房X光攝影檢查報告")
        target := "乳房X光攝影檢查報告"
    else if WinExist("mammo.html")
        target := "mammo.html"

    if (target = "") {
        ToolTip("找不到「乳房X光攝影檢查報告」視窗，請先在瀏覽器開啟報告頁。")
        SetTimer(() => ToolTip(), -3500)
        return
    }

    WinActivate(target)
    WinWaitActive(target, , 1)
    Sleep(120)
    Send("^v")
}
