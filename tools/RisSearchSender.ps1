param([switch]$SelfTest)
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSEdition -ne 'Desktop') { throw '請使用 Windows PowerShell 5.1 (powershell.exe)。' }
Add-Type -AssemblyName System.Windows.Forms,System.Drawing,System.Web.Extensions
$source = @'
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

public sealed class RisSearchSender : Form {
    const string Prefix="MAMMO_SEARCH_V1:";
    const string Panel="F0/JRootPane[0]/JLayeredPane[0]/JPanel[0]/JPanel[0]/CloseAndMaxTabbedPane[0]/ReportMainPanel[0]/JSplitPane[0]/ReportMainPanel$PatientBasicPanel[0]/PohaiTextField";
    const int Hotkey=1408;
    [DllImport("user32.dll")] static extern bool RegisterHotKey(IntPtr h,int id,uint mods,uint key);
    [DllImport("user32.dll")] static extern bool UnregisterHotKey(IntPtr h,int id);
    [DllImport("user32.dll")] static extern uint GetClipboardSequenceNumber();
    static readonly JavaScriptSerializer Json=new JavaScriptSerializer();
    static string Field(Dictionary<string,object> row,string key) {
        object v;
        return row.TryGetValue(key,out v) && v is string ? ((string)v).Trim() : "";
    }
    static bool Yes(Dictionary<string,object> row,string key) {
        object v;
        return row.TryGetValue(key,out v) && true.Equals(v);
    }
    static void Require(bool condition,string message) {
        if(!condition) throw new InvalidOperationException(message);
    }
    static bool Identifier(string s) { return Regex.IsMatch(s,@"\A[A-Za-z0-9-]{1,40}\z"); }
    static string Date(string raw) {
        var m=Regex.Match(raw,@"\A([0-9]{4})[-./]([0-9]{1,2})[-./]([0-9]{1,2})(?:[T\s].*)?\z");
        if(m.Success) raw=m.Groups[1].Value+m.Groups[2].Value.PadLeft(2,'0')+m.Groups[3].Value.PadLeft(2,'0');
        DateTime d;
        Require(DateTime.TryParseExact(raw,"yyyyMMdd",CultureInfo.InvariantCulture,DateTimeStyles.None,out d)
            && d.Year>=1900 && d.Year<=2100,"RIS 本次攝影日期缺漏或無效。");
        return d.ToString("yyyy-MM-dd",CultureInfo.InvariantCulture);
    }
    // Mirrors read_worklist_row and same_accession. Always send the image-side accession.
    static string[] Confirm(Dictionary<string,object> row) {
        Require(Yes(row,"ok") && Yes(row,"rowFound") && Yes(row,"rowMatchesVisible"),
            "目前檢單尚未載入或畫面與選取列不符，請在 RIS 開啟測試檢單。");
        string pid=Field(row,"patientId"), acc=Field(row,"accessionNo"), visible=Field(row,"visibleAccessionNo");
        Require(Identifier(pid) && pid==Field(row,"visiblePatientId"),"畫面與選取列病歷號缺漏或不一致，已停止。");
        Require(Identifier(acc) && Identifier(visible) && (acc==visible || acc==visible+"001" || visible==acc+"001"),
            "畫面與選取列檢單號缺漏或不一致，已停止。");
        return new[]{pid,acc,Date(Field(row,"examDate"))};
    }
    static Dictionary<string,object> ReadFile(string path) {
        return Json.Deserialize<Dictionary<string,object>>(File.ReadAllText(path,Encoding.UTF8));
    }
    static Dictionary<string,object> Selectors(string here) {
        string local=Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        foreach(string dir in new[]{Path.Combine(local,"MammoSoon"),Path.Combine(local,"MammoSoon-RisBridge"),
            Path.Combine(local,"MammoSoonRisBridge"),here,Path.Combine(here,@"..\right-pc\ris_bridge")}) {
            string file=Path.Combine(dir,"ris_selectors.json");
            if(File.Exists(file)) return ReadFile(file);
        }
        return new Dictionary<string,object>();
    }
    static string[] Read(int port,string token,Dictionary<string,object> sel) {
        var req=new Dictionary<string,object>();
        req["cmd"]="read_worklist_row"; req["token"]=token;
        string pid=Field(sel,"patientPath"), acc=Field(sel,"accessionPath");
        req["patientPath"]=pid==""?Panel+"[2]":pid;
        req["accessionPath"]=acc==""?Panel+"[1]":acc;
        using(var client=new TcpClient()) {
            client.ReceiveTimeout=3000; client.SendTimeout=3000;
            client.Connect(IPAddress.Loopback,port);
            using(var stream=client.GetStream())
            using(var reader=new StreamReader(stream,Encoding.UTF8)) {
                var bytes=Encoding.UTF8.GetBytes(Json.Serialize(req)+"\n");
                stream.Write(bytes,0,bytes.Length);
                string line=reader.ReadLine();
                Require(!String.IsNullOrEmpty(line),"RIS 沒有回應。");
                return Confirm(Json.Deserialize<Dictionary<string,object>>(line));
            }
        }
    }
    static string Packet(string[] a,string[] b) {
        Require(a[0]==b[0] && a[1]==b[1] && a[2]==b[2],"讀取期間 RIS 換單，請等待載入完成再送。");
        return Prefix+Guid.NewGuid().ToString("N")+"|"+DateTime.UtcNow.Ticks.ToString(CultureInfo.InvariantCulture)
            +"|"+String.Join("|",b);
    }
    readonly string here;
    readonly Label status=new Label();
    readonly CheckBox consent=new CheckBox();
    readonly Button send=new Button();
    readonly NotifyIcon icon=new NotifyIcon();
    readonly System.Windows.Forms.Timer timer=new System.Windows.Forms.Timer();
    bool hot,busy;
    string sent;
    uint sequence;
    DateTime expire;
    void ClearOwn() {
        if(sent==null) return;
        try {
            if(sequence==GetClipboardSequenceNumber() && Clipboard.GetText()==sent && sequence==GetClipboardSequenceNumber())
                Clipboard.Clear();
            sent=null;
        } catch(ExternalException) { }
    }
    void SendCase() {
        if(busy || !consent.Checked) return;
        busy=true;
        string summary="未送出";
        try {
            uint original=GetClipboardSequenceNumber();
            string path=Path.Combine(Path.GetTempPath(),"infinitt_ris_bridge.json");
            Require(File.Exists(path),"找不到 RIS Bridge，請確認 Java RIS 及 Mammo Soon 橋接已啟動。");
            var state=ReadFile(path);
            int port=Convert.ToInt32(state["port"]);
            string token=Field(state,"token");
            Require(token.Length>0 && port>0 && port<=65535,"RIS Bridge 狀態無效。");
            var sel=Selectors(here);
            var first=Read(port,token,sel);
            Thread.Sleep(250);
            var last=Read(port,token,sel);
            string text=Packet(first,last);
            Require(Field(ReadFile(path),"token")==token,"RIS 已重新啟動，請重試。");
            Require(original==GetClipboardSequenceNumber(),"剪貼簿剛更新，請確認其他傳送完成再試。");
            Clipboard.SetText(text);
            sent=text; sequence=GetClipboardSequenceNumber(); expire=DateTime.UtcNow.AddSeconds(30);
            summary="已複製到剪貼簿，請看左機核對結果。";
            status.Text=summary+"\nPID   "+last[0]+"     影像檢單   "+last[1]+"\n攝影日   "+last[2];
        } catch(InvalidOperationException ex) { status.Text=summary+"　"+ex.Message; }
          catch(ExternalException) { status.Text="剪貼簿忙碌，請稍後重試。"; }
          catch(Exception) { status.Text="無法讀取 RIS，請檢查 Bridge 連線、版本及檢單狀態。"; }
        finally {
            busy=false;
            if(WindowState==FormWindowState.Minimized || Form.ActiveForm!=this)
                icon.ShowBalloonTip(2500,"RIS 搜尋",status.Text.Split('\n')[0],ToolTipIcon.Info);
        }
    }
    protected override void WndProc(ref Message m) {
        if(m.Msg==0x312 && m.WParam.ToInt32()==Hotkey) { SendCase(); return; }
        base.WndProc(ref m);
    }
    RisSearchSender(string folder) {
        here=folder; Text="Mammo Soon   /   RIS 傳送測試";
        Font=new Font("Microsoft JhengHei UI",11);
        StartPosition=FormStartPosition.CenterScreen; AutoSize=true; AutoSizeMode=AutoSizeMode.GrowAndShrink;
        FormBorderStyle=FormBorderStyle.FixedSingle; MaximizeBox=false;
        BackColor=Color.FromArgb(239,245,247); ForeColor=Color.FromArgb(26,53,72);
        var p=new FlowLayoutPanel{AutoSize=true,FlowDirection=FlowDirection.TopDown,WrapContents=false,Padding=new Padding(18)};
        Controls.Add(p);
        p.Controls.Add(new Label{Text="RIS → 左機 Local Search",AutoSize=true,Font=new Font(Font,FontStyle.Bold)});
        p.Controls.Add(new Label{AutoSize=true,Text="請先在左機啟用接收，然後在 RIS 開啟測試檢單。\n傳送將覆蓋共用剪貼簿，可能保留在剪貼簿歷程。\n不寫入 RIS。左機可選擇核對後自動雙擊開片。"});
        consent.Text="只使用測試資料，啟用 Ctrl + Alt + F8"; consent.AutoSize=true; p.Controls.Add(consent);
        consent.CheckedChanged+=delegate {
            if(hot) UnregisterHotKey(Handle,Hotkey);
            hot=consent.Checked && RegisterHotKey(Handle,Hotkey,0x4003,0x77);
            send.Enabled=consent.Checked;
            status.Text=!consent.Checked?"傳送已停用。":hot?"可切回 RIS 按 Ctrl + Alt + F8 傳送。":"快捷鍵已被占用，請改按上方按鈕。";
        };
        send.Text="讀取並傳送目前 RIS 檢單"; send.AutoSize=true; send.Enabled=false;
        send.Padding=new Padding(10,6,10,6); send.BackColor=Color.Teal; send.ForeColor=Color.White;
        send.Click+=delegate { SendCase(); }; p.Controls.Add(send);
        status.MinimumSize=new Size(460,90); status.MaximumSize=new Size(510,0); status.AutoSize=true;
        status.BackColor=Color.White; status.Padding=new Padding(8); p.Controls.Add(status);
        icon.Icon=SystemIcons.Information; icon.Text="RIS 傳送測試"; Shown+=delegate { icon.Visible=true; };
        timer.Interval=1000; timer.Tick+=delegate { if(sent!=null && DateTime.UtcNow>=expire) ClearOwn(); };
        timer.Start();
        FormClosing+=delegate { if(hot) UnregisterHotKey(Handle,Hotkey); timer.Dispose(); icon.Dispose(); ClearOwn(); };
    }
    public static void Launch(string folder) {
        Application.EnableVisualStyles();
        using(var form=new RisSearchSender(folder)) form.ShowDialog();
    }

    public static string Test() {
        var row=new Dictionary<string,object>{
            {"ok",true},{"rowFound",true},{"rowMatchesVisible",true},{"patientId","0012345"},
            {"visiblePatientId","0012345"},{"accessionNo","123456789"},{"visibleAccessionNo","123456789"},
            {"examDate","2026/12/17 10:00"}};
        // Mock the Java bridge on an ephemeral loopback port. No RIS state or clipboard access.
        var server=new TcpListener(IPAddress.Loopback,0);
        string[] a;
        server.Start();
        try {
            string reply=Json.Serialize(row);
            var mock=System.Threading.Tasks.Task.Factory.StartNew(delegate {
                using(var socket=server.AcceptTcpClient())
                using(var stream=socket.GetStream())
                using(var reader=new StreamReader(stream,Encoding.UTF8)) {
                    socket.ReceiveTimeout=3000;
                    string request=reader.ReadLine();
                    byte[] bytes=Encoding.UTF8.GetBytes(reply+"\n");
                    stream.Write(bytes,0,bytes.Length);
                    return request;
                }
            });
            a=Read(((IPEndPoint)server.LocalEndpoint).Port,"test",new Dictionary<string,object>());
            var req=Json.Deserialize<Dictionary<string,object>>(mock.Result);
            Require(Field(req,"cmd")=="read_worklist_row" && Field(req,"token")=="test"
                && Field(req,"patientPath")==Panel+"[2]" && Field(req,"accessionPath")==Panel+"[1]","bridge");
        } finally { server.Stop(); }
        Require(a[2]=="2026-12-17","date");
        row["accessionNo"]="123456789001";
        var b=Confirm(row);
        bool rejected=false;
        try { Packet(a,b); } catch(InvalidOperationException) { rejected=true; }
        Require(rejected,"changed");
        foreach(string k in new[]{"patientId","visibleAccessionNo","examDate","rowMatchesVisible","rowFound"}) {
            var bad=new Dictionary<string,object>(row); bad[k]="invalid";
            rejected=false;
            try { Confirm(bad); } catch(InvalidOperationException) { rejected=true; }
            Require(rejected,k);
        }
        using(var form=new RisSearchSender("")) { Require(form.Controls.Count>0,"UI"); form.icon.Dispose(); form.timer.Dispose(); }
        return Packet(a,a);
    }
}
'@
Add-Type -TypeDefinition $source -ReferencedAssemblies System,System.Core,System.Drawing,System.Windows.Forms,System.Web.Extensions
if($SelfTest){[RisSearchSender]::Test()}else{[RisSearchSender]::Launch($PSScriptRoot)}

