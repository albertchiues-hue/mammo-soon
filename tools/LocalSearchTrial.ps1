param([switch]$SelfTest)
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSEdition -ne 'Desktop') { throw '請用 Windows PowerShell 5.1 (powershell.exe) 執行。' }
Add-Type -AssemblyName System.Drawing,System.Windows.Forms
$cp = New-Object System.CodeDom.Compiler.CompilerParameters
$cp.GenerateInMemory = $true
foreach ($name in 'System','System.Core','System.Drawing','System.Windows.Forms','System.Xml','System.Runtime','System.Runtime.WindowsRuntime') {
    [void]$cp.ReferencedAssemblies.Add([Reflection.Assembly]::LoadWithPartialName($name).Location)
}
foreach ($name in 'Foundation','Media','Graphics','Storage','Globalization') {
    [void]$cp.ReferencedAssemblies.Add("$env:windir\System32\WinMetadata\Windows.$name.winmd")
}
$src = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;
using System.Xml.Serialization;
using Windows.Media.Ocr;
using Windows.Graphics.Imaging;
using Windows.Storage.Streams;

public class LocalSearchTrial : Form {
    [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr mode);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(Point point);
    [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr window,uint flag);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h,out uint pid);
    [DllImport("user32.dll")] static extern short GetAsyncKeyState(int key);
    [DllImport("user32.dll")] static extern bool SetCursorPos(int x,int y);
    [DllImport("user32.dll")] static extern void mouse_event(uint action,uint x,uint y,uint data,UIntPtr extra);
    [DllImport("user32.dll")] static extern void keybd_event(byte key,byte scan,uint flags,UIntPtr extra);

    public class LayoutData {
        public Rectangle Desktop;
        public string ListProcess, DialogProcess;
        public string ViewerProcess;
        public Rectangle[] Viewer;
        public Rectangle[] List, Dialog;
        public byte[] LocalStamp, SearchStamp;
        public int Highlight;
    }
    static readonly string path=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        "MammoSoon","LocalSearchTrial-v1.xml");
    LayoutData config=new LayoutData();
    static OcrEngine engine;
    static void Check(bool ok,string message) { if(!ok) throw new InvalidOperationException(message); }
    static void InitOcr() {
        if(engine==null) engine=OcrEngine.TryCreateFromUserProfileLanguages();
        Check(engine!=null,"找不到 Windows OCR 語言包。未開始搜尋。");
    }
    static string Read(Bitmap image,Rectangle box) {
        InitOcr();
        using(var crop=image.Clone(box,PixelFormat.Format32bppArgb)) {
            // Remove empty right margin, normalize both dark and light rows.
            int bg=Gray(crop.GetPixel(1,crop.Height/2)), left=crop.Width,right=-1;
            for(int x=0;x<crop.Width;x++) for(int y=0;y<crop.Height;y++) {
                int d=Math.Abs(Gray(crop.GetPixel(x,y))-bg);
                if(d>45){ left=Math.Min(left,x); right=x; }
                int g=Math.Max(0,255-2*d);
                crop.SetPixel(x,y,Color.FromArgb(g,g,g));
            }
            if(right<left) return "";
            int scale=Math.Max(1,Math.Min(4,90/crop.Height));
            var segments=new List<Rectangle>();
            int first=-1;
            for(int x=left;x<=right+1;x++) {
                bool ink=false;
                if(x<=right)for(int y=0;y<crop.Height;y++) if(crop.GetPixel(x,y).R<105) {ink=true;break;}
                if(ink && first<0)first=x;
                if(!ink && first>=0) {segments.Add(new Rectangle(first,0,x-first,crop.Height));first=-1;}
            }
            if(segments.Count==0)return "";
            int width=segments.Sum(seg=>seg.Width+4)*scale+32, height=crop.Height*scale+24;
            using(var large=new Bitmap(width,height,PixelFormat.Format32bppArgb))
            using(var data=new DataWriter())
            using(var b=new SoftwareBitmap(BitmapPixelFormat.Bgra8,width,height)) {
                using(var g=Graphics.FromImage(large)) {
                    g.Clear(Color.White);
                    int dest=16;
                    g.InterpolationMode=System.Drawing.Drawing2D.InterpolationMode.NearestNeighbor;
                    g.PixelOffsetMode=System.Drawing.Drawing2D.PixelOffsetMode.Half;
                    foreach(var seg in segments) {
                        g.DrawImage(crop,new Rectangle(dest,12,seg.Width*scale,crop.Height*scale),seg,GraphicsUnit.Pixel);
                        dest+=(seg.Width+4)*scale;
                    }
                }
                BitmapData pixels=large.LockBits(new Rectangle(0,0,width,height),ImageLockMode.ReadOnly,large.PixelFormat);
                byte[] raw=new byte[width*height*4];
                try { Marshal.Copy(pixels.Scan0,raw,0,raw.Length); } finally { large.UnlockBits(pixels); }
                data.WriteBytes(raw); b.CopyFromBuffer(data.DetachBuffer());
                var job=engine.RecognizeAsync(b);
                var timer=Stopwatch.StartNew();
                while(job.Status==Windows.Foundation.AsyncStatus.Started) {
                    Check(timer.ElapsedMilliseconds<5000,"OCR 逾時。"); Thread.Sleep(10);
                }
                var result=job.GetResults();
                if(result.Lines.Count!=1) return "";
                return Regex.Replace(result.Text,@"\s+","");
            }
        }
    }
    static int Gray(Color c) { return (c.R*3+c.G*6+c.B)/10; }
    static string Date(string value) {
        DateTime day;
        value=Regex.Replace(value,@"(?<=[0-9])[一—–－](?=[0-9])","-");
        string[] formats={"yyyy-M-d","yyyy/M/d","yyyy.M.d","yyyyMMdd","d-MMM-yyyy","dMMMyyyy","MMM-d-yyyy","MMMd,yyyy"};
        return DateTime.TryParseExact(value,formats,CultureInfo.InvariantCulture,DateTimeStyles.None,out day)
            ? day.ToString("yyyy-MM-dd",CultureInfo.InvariantCulture) : "";
    }
    static bool ValidId(string value) { return Regex.IsMatch(value,@"\A[A-Za-z0-9-]{1,40}\z"); }
    static bool SameOrder(string a,string b) {
        if(!ValidId(a) || !ValidId(b)) return false;
        a=a.ToUpperInvariant(); b=b.ToUpperInvariant();
        return a==b || a==b+"001" || b==a+"001";
    }
    static bool[] CompareFields(string[] expected,string[] actual) {
        string day=Date(expected[2]);
        return new[]{ValidId(actual[0]) && actual[0]==expected[0],SameOrder(expected[1],actual[1]),
            day!="" && day==Date(actual[2])};
    }
    static bool Match(string[] expected,string[] actual) {
        return CompareFields(expected,actual).All(v=>v);
    }
    static string CodeAt(string s,int i) {
        if(i>=s.Length) return "已結束";
        int code=Char.IsSurrogatePair(s,i)?Char.ConvertToUtf32(s,i):(int)s[i];
        return "U+"+code.ToString("X4");
    }
    static string Report(string[] expected,string[] actual,bool unchanged) {
        var ok=CompareFields(expected,actual);
        bool all=ok.All(v=>v);
        string verdict=all?"反白列三項相符，請人工確認。":"反白列核對未通過，請人工確認。";
        if(unchanged) verdict="反白資料未變，無法確認本次命中。"+(all?"三項相符。":"核對未通過。");
        var lines=new List<string>{verdict};
        string[] labels={"病歷號","檢單號","攝影日"};
        for(int i=0;i<3;i++) {
            string state=ok[i]?"相符":actual[i]==""?"未讀到":"不符";
            string a=expected[i],b=actual[i];
            if(i==1 && ok[i] && a!=b)
                state+=a.Length!=b.Length?"（001 尾碼）":"（忽略大小寫）";
            lines.Add(labels[i]+"  "+state+"    預期 "+a+"    OCR "+(b==""?"—":b));
            if(i==1 && !ok[i] && b!="") {
                int j=0;
                while(j<a.Length && j<b.Length && Char.ToUpperInvariant(a[j])==Char.ToUpperInvariant(b[j])) j++;
                if(j<a.Length || j<b.Length)
                    lines.Add("檢單號第 "+(j+1)+" 字元    預期 "+CodeAt(a,j)+"    OCR "+CodeAt(b,j));
            }
        }
        return String.Join("\r\n",lines);
    }
    static byte[] Stamp(Bitmap img,Rectangle r) {
        var values=new List<byte>();
        for(int y=0;y<r.Height;y+=2) for(int x=0;x<r.Width;x+=2)
            values.Add((byte)Gray(img.GetPixel(r.X+x,r.Y+y)));
        return values.ToArray();
    }
    static bool Similar(byte[] a,byte[] b) {
        if(a==null || b==null || a.Length!=b.Length || a.Length<40) return false;
        double u=a.Average(v=>(double)v),v0=b.Average(v=>(double)v);
        double aa=0,bb=0,ab=0;
        for(int i=0;i<a.Length;i++){
            double x=a[i]-u,y=b[i]-v0; aa+=x*x; bb+=y*y; ab+=x*y;
        }
        return aa>100*a.Length && bb>100*a.Length && ab>0.92*Math.Sqrt(aa*bb);
    }
    static int Shade(Bitmap img,Rectangle r) {
        var hist=new Dictionary<int,int>();
        for(int x=r.Left;x<r.Right;x+=2) for(int y=r.Top;y<r.Bottom;y+=2) {
            int c=img.GetPixel(x,y).ToArgb();
            hist[c]=hist.ContainsKey(c)?hist[c]+1:1;
        }
        return hist.OrderByDescending(pair=>pair.Value).First().Key;
    }
    static bool Near(Color a,Color b) {
        return Math.Abs(a.R-b.R)+Math.Abs(a.G-b.G)+Math.Abs(a.B-b.B)<42;
    }
    // An unselected list must still show populated, light-background data columns.
    // A blank, obscured or partially highlighted table is not evidence of no selection.
    static bool PlainColumns(Bitmap table,LayoutData c) {
        for(int i=2;i<=4;i++) {
            var cell=c.List[i];
            int inkLines=0,lightLines=0;
            for(int y=0;y<table.Height;y+=2) {
                int light=0,ink=0;
                for(int j=0;j<48;j++) {
                    int value=Gray(table.GetPixel(cell.Left-c.List[1].Left+j*cell.Width/48,y));
                    if(value>=145) light++;
                    if(value<110) ink++;
                }
                if(light>=26) {
                    lightLines++;
                    if(ink>=2) inkLines++;
                }
            }
            if(lightLines<0.45*table.Height || inkLines<3) return false;
        }
        return true;
    }
    static Rectangle[] Locate(Bitmap table,LayoutData c,bool allowNone=false) {
        var bounds=c.List[1];
        var bands=new List<Rectangle>();
        int start=-1, h=c.List[2].Height, possibleRun=0;
        bool partial=false;
        for(int y=0;y<=table.Height;y++){
            int matching=0,possible=0;
            for(int i=2;y<table.Height && i<=4;i++) {
                Rectangle cell=c.List[i]; int hits=0;
                for(int j=0;j<24;j++)
                    if(Near(table.GetPixel(cell.Left-bounds.Left+j*cell.Width/24,y),Color.FromArgb(c.Highlight))) hits++;
                if(hits>=10) matching++;
                if(hits>=8) possible++;
            }
            bool ok=matching==3;
            possibleRun=!ok && possible>0?possibleRun+1:0;
            if(possibleRun>=3) partial=true;
            if(ok && start<0) start=y;
            if(!ok && start>=0) {
                if(y-start>=3) bands.Add(new Rectangle(0,start,bounds.Width,y-start));
                start=-1;
            }
        }
        if(allowNone && bands.Count==0 && !partial && PlainColumns(table,c)) return new Rectangle[0];
        Check(!partial && bands.Count==1 && bands[0].Height>=h*0.62 && bands[0].Height<=h*1.55,
            "找不到唯一反白列。請確認清單已反白、欄位未移動，且只選取一列。");
        var row=bands[0];
        return c.List.Skip(2).Select(cell=>new Rectangle(cell.X-bounds.X,row.Y,cell.Width,row.Height)).ToArray();
    }
    static string[] Extract(Bitmap table,LayoutData c) {
        return Locate(table,c).Select(box=>Read(table,box)).ToArray();
    }
    static Bitmap Grab(Rectangle r) {
        var bmp=new Bitmap(r.Width,r.Height);
        using(var g=Graphics.FromImage(bmp)) g.CopyFromScreen(r.Location,Point.Empty,r.Size);
        return bmp;
    }
    static Rectangle Physical(Rectangle box) { box.Offset(SystemInformation.VirtualScreen.Location); return box; }
    [DllImport("user32.dll")] static extern uint GetClipboardSequenceNumber();
    static uint? receiving;
    static void CheckSequence() {
        if(receiving.HasValue) Check(receiving.Value==GetClipboardSequenceNumber(),"搜尋中剪貼簿改變，請人工檢查畫面後重新傳送。");
    }
    static void Pause(int ms) {
        for(int i=0;i<ms;i+=25) {
            CheckSequence();
            if(GetAsyncKeyState(27)<0) throw new OperationCanceledException();
            Thread.Sleep(Math.Min(25,ms-i));
        }
    }
    static void Idle() {
        foreach(int k in new[]{1,2,16,17,18,27,91,92})
            Check(GetAsyncKeyState(k)>=0,"有滑鼠按鈕或修飾鍵按住，已停止。");
    }
    static uint ProcessId(IntPtr h) { uint id; GetWindowThreadProcessId(h,out id); return id; }
    static string Foreground() {
        using(var p=Process.GetProcessById((int)ProcessId(GetForegroundWindow()))) {
            Check(string.Equals(p.MainModule.FileVersionInfo.ProductName,"SecurView",StringComparison.OrdinalIgnoreCase)
                && !Regex.IsMatch(p.ProcessName,"Barcode|BackgroundScreen|AutoFetcher|XAppInterface",RegexOptions.IgnoreCase),
                "前景不是可辨識的 SecurView 視窗，已停止。");
            return p.ProcessName;
        }
    }
    static void Guard(IntPtr h) {
        CheckSequence();
        Idle(); Check(h!=IntPtr.Zero && h==GetForegroundWindow(),"焦點改變，已停止。");
    }
    static void Key(IntPtr h,byte key,bool shift=false) {
        Guard(h);
        if(shift) keybd_event(16,0,0,UIntPtr.Zero);
        try { keybd_event(key,0,0,UIntPtr.Zero); keybd_event(key,0,2,UIntPtr.Zero); }
        finally { if(shift) keybd_event(16,0,2,UIntPtr.Zero); }
    }
    static void TypeAcc(string acc,bool caps,System.Action<byte,bool> send,System.Action<int> pause) {
        Check(ValidId(acc),"檢單號格式不支援。");
        foreach(char ch in acc) {
            byte key=ch=='-'?(byte)189:(byte)char.ToUpperInvariant(ch);
            send(key,char.IsLetter(ch) && char.IsUpper(ch)!=caps);
            pause(5);
        }
    }
    static bool Visible(Rectangle r,byte[] stamp) {
        using(var image=Grab(Physical(r))) return Similar(Stamp(image,new Rectangle(Point.Empty,image.Size)),stamp);
    }
    static void Click(IntPtr h,Rectangle box,byte[] stamp) {
        Guard(h);
        Check(Visible(box,stamp),"按鈕外觀不符，已停止。");
        Rectangle r=Physical(box);
        var pt=new Point(r.X+r.Width/2,r.Y+r.Height/2);
        Check(ProcessId(WindowFromPoint(pt))==ProcessId(h),"按鈕被其他程式遮住。");
        Check(SetCursorPos(pt.X,pt.Y),"滑鼠定位失敗。");
        Guard(h);
        Check(Cursor.Position==pt && ProcessId(WindowFromPoint(pt))==ProcessId(h),"滑鼠位置改變。");
        mouse_event(2,0,0,0,UIntPtr.Zero); mouse_event(4,0,0,0,UIntPtr.Zero);
    }

    class Picker : Form {
        readonly string[] labels;
        readonly bool centerBanner;
        public List<Rectangle> boxes=new List<Rectangle>();
        Point origin;
        bool dragging;
        Rectangle active;
        public Picker(Bitmap image,string[] names,bool center) {
            labels=names;
            centerBanner=center;
            FormBorderStyle=FormBorderStyle.None; StartPosition=FormStartPosition.Manual;
            Bounds=SystemInformation.VirtualScreen; TopMost=true; DoubleBuffered=true;
            BackgroundImageLayout=ImageLayout.None; BackgroundImage=image; Cursor=Cursors.Cross;
            KeyPreview=true;
        }
        protected override void OnKeyDown(KeyEventArgs e) {
            if(e.KeyCode==Keys.Escape) DialogResult=DialogResult.Cancel;
            if(e.KeyCode==Keys.Back && boxes.Count>0) { boxes.RemoveAt(boxes.Count-1); Invalidate(); }
        }
        protected override void OnMouseDown(MouseEventArgs e) {
            if(e.Button!=MouseButtons.Left) return;
            origin=e.Location; dragging=true; active=Rectangle.Empty;
        }
        protected override void OnMouseMove(MouseEventArgs e) {
            if(!dragging) return;
            active=Rectangle.FromLTRB(Math.Min(origin.X,e.X),Math.Min(origin.Y,e.Y),Math.Max(origin.X,e.X),Math.Max(origin.Y,e.Y));
            Invalidate();
        }
        protected override void OnMouseUp(MouseEventArgs e) {
            if(!dragging) return;
            dragging=false;
            if(active.Width>=15 && active.Height>=8 && ClientRectangle.Contains(active)) boxes.Add(active);
            if(boxes.Count==labels.Length) DialogResult=DialogResult.OK;
            Invalidate();
        }
        protected override void OnPaint(PaintEventArgs e) {
            base.OnPaint(e);
            if(boxes.Count>=labels.Length) return;
            using(var pen=new Pen(Color.Lime,2)) {
                foreach(var r in boxes)e.Graphics.DrawRectangle(pen,r);
                if(dragging)e.Graphics.DrawRectangle(Pens.Yellow,active);
            }
            string title=(boxes.Count+1)+"/"+labels.Length+"   "+labels[boxes.Count]+"    |    退格重框    Esc 取消";
            using(var font=new Font("Microsoft JhengHei",13,FontStyle.Bold)) {
                foreach(Screen screen in Screen.AllScreens) {
                    Rectangle area=screen.Bounds;
                    area.Offset(-Left,-Top);
                    Rectangle banner=new Rectangle(area.X,area.Y+(centerBanner?area.Height/2:0),area.Width,48);
                    e.Graphics.FillRectangle(Brushes.MidnightBlue,banner);
                    TextRenderer.DrawText(e.Graphics,title,font,banner,Color.White,TextFormatFlags.HorizontalCenter|TextFormatFlags.VerticalCenter);
                }
            }
        }
    }
    static Rectangle[] Pick(Bitmap img,string[] labels,bool centerBanner=false) {
        using(var p=new Picker(img,labels,centerBanner)) {
            if(p.ShowDialog()!=DialogResult.OK) throw new OperationCanceledException();
            return p.boxes.ToArray();
        }
    }
    void Calibrate(int step) {
        IntPtr h=GetForegroundWindow();
        string name=Foreground();
        Guard(h);
        Rectangle area=SystemInformation.VirtualScreen;
        using(var img=Grab(area)) {
            Guard(h);
            if(step==4) {
                Check(!Visible(config.List[0],config.LocalStamp),"請先打開測試影像並顯示初始版面。");
                var r=Pick(img,new[]{"當次影像的病歷號，只框數值並保留少許空白","當次影像的攝影日期，只框日期，不含時間或標籤"},true);
                Check(!r[0].IntersectsWith(r[1]) && r.All(x=>x.Width<1100 && x.Height<150),"請分開框選病歷號和日期。");
                var values=r.Select(box=>Read(img,box)).ToArray();
                Check(ValidId(values[0]) && Date(values[1])!="","無法讀取初始版面，請重框。PID "+values[0]+"  日期 "+values[1]);
                config.Viewer=r; config.ViewerProcess=name;
                message.Text="已儲存初始版面。請核對當次影像讀值。\r\nPID "+values[0]+"  攝影日 "+values[1];
            } else if(step==0) {
                var r=Pick(img,new[]{"框 Local Search 按鈕，包含文字","框清單資料區，包含三欄及所有可見列，不含標題、按鈕",
                    "框反白列的 Patient ID 整格內側，保留左右空白","框同一反白列的 Accession Number 整格內側",
                    "框同一反白列的 Study Date 整格內側"});
                var cells=r.Skip(2).ToArray();
                Check(cells.All(x=>r[1].Contains(x) && x.Width<1100 && x.Height<150 && Math.Abs(x.Top-r[2].Top)<r[2].Height/2)
                    && !cells[0].IntersectsWith(cells[1]) && !cells[0].IntersectsWith(cells[2]) && !cells[1].IntersectsWith(cells[2]),
                    "三格必須在資料區的同一列，且不能重疊。");
                var c=new LayoutData{Desktop=area,List=r,ListProcess=name,LocalStamp=Stamp(img,r[0]),Highlight=Shade(img,r[2])};
                Check(Similar(c.LocalStamp,c.LocalStamp),"Local Search 按鈕文字不清楚。");
                using(var table=img.Clone(r[1],img.PixelFormat)) {
                    var band=Locate(table,c)[0];
                    Check(band.Contains(r[2].Left-r[1].Left+2,r[2].Top-r[1].Top+r[2].Height/2),"請框選反白列。");
                }
                config=c;
            } else {
                var r=Pick(img,new[]{"框搜尋視窗的 Search 按鈕，包含文字","框空白 Accession number 輸入格內側，不含邊框或標籤"});
                var stamp=Stamp(img,r[0]);
                Check(Similar(stamp,stamp) && !r[0].IntersectsWith(r[1]) && Blank(img,r[1]),"請框清楚的 Search 按鈕與空白輸入框內側。");
                config.SearchStamp=stamp; config.Dialog=r; config.DialogProcess=name;
            }
        }
        Directory.CreateDirectory(Path.GetDirectoryName(path));
        using(var file=File.Create(path)) new XmlSerializer(typeof(LayoutData)).Serialize(file,config);
    }
    static bool Blank(Bitmap img,Rectangle r) {
        Color bg=Color.FromArgb(Shade(img,r)); int dark=0;
        for(int y=r.Top;y<r.Bottom;y++) for(int x=r.Left;x<r.Right;x++)
            if(Math.Abs(Gray(img.GetPixel(x,y))-Gray(bg))>50) dark++;
        return dark<5;
    }
    // Ignore a blinking caret. Only the result row is read by OCR.
    static bool HasInput(Bitmap img,Rectangle r) {
        int bg=Gray(Color.FromArgb(Shade(img,r))), columns=0;
        for(int x=r.Left;x<r.Right;x++) {
            int ink=0;
            for(int y=r.Top;y<r.Bottom;y++) {
                if(Math.Abs(Gray(img.GetPixel(x,y))-bg)>50 && ++ink>=2) {
                    if(++columns>=5) return true;
                    break;
                }
            }
        }
        return false;
    }
    // Diagnostic only. Never move a calibrated control or authorize a click from this score.
    const int Radius=16;
    static double Nearby(Bitmap image,Rectangle box,byte[] reference,out Point shift,out double best) {
        int w=image.Width,h=image.Height;
        var gray=new byte[w*h];
        for(int y=0;y<h;y++) for(int x=0;x<w;x++) gray[y*w+x]=(byte)Gray(image.GetPixel(x,y));
        double n=reference.Length,mean=reference.Average(v=>(double)v);
        double variance=reference.Sum(v=>(v-mean)*(v-mean));
        double origin=double.NaN;
        best=double.NaN; shift=Point.Empty;
        if(n<40 || variance<=100*n || n!=((box.Width+1)/2)*((box.Height+1)/2)) return origin;
        for(int top=0;top<=h-box.Height;top++) for(int left=0;left<=w-box.Width;left++) {
            double sum=0,squares=0,product=0;
            int k=0;
            for(int y=0;y<box.Height;y+=2) {
                int start=(top+y)*w+left;
                for(int x=0;x<box.Width;x+=2) {
                    int v=gray[start+x];
                    sum+=v; squares+=v*v; product+=v*reference[k++];
                }
            }
            double energy=squares-sum*sum/n;
            if(energy<=100*n) continue;
            double score=(product-sum*mean)/Math.Sqrt(energy*variance);
            var delta=new Point(left-box.Left,top-box.Top);
            if(delta.IsEmpty) origin=score;
            if(double.IsNaN(best) || score>best || (score==best && delta.IsEmpty)) {
                best=score; shift=delta;
            }
        }
        return origin;
    }
    static string Score(double v) {
        return double.IsNaN(v)?"對比不足":(100*v).ToString("0.00")+"%";
    }
    static bool AllowedDialog(LayoutData c,string name,uint pid,uint listPid,uint ownerPid) {
        // Foreground() has already checked SecurView product metadata and excluded background helpers.
        return pid!=0 && listPid!=0 && !String.IsNullOrEmpty(name) &&
            (String.Equals(name,c.DialogProcess,StringComparison.OrdinalIgnoreCase) ||
             (pid==listPid && String.Equals(name,c.ListProcess,StringComparison.OrdinalIgnoreCase)) ||
             (pid!=listPid && ownerPid==listPid));
    }
    static bool InWindow(IntPtr window,Rectangle box) {
        Rectangle r=Physical(box);
        return window!=IntPtr.Zero && GetAncestor(WindowFromPoint(new Point(r.X+r.Width/2,r.Y+r.Height/2)),2)==window;
    }
    bool DialogReady(IntPtr window,string name,uint listPid) {
        var c=config;
        return window==GetForegroundWindow() &&
            AllowedDialog(c,name,ProcessId(window),listPid,ProcessId(GetAncestor(window,3))) &&
            InWindow(window,c.Dialog[0]) && InWindow(window,c.Dialog[1]) &&
            Visible(c.Dialog[0],c.SearchStamp) && window==GetForegroundWindow();
    }
    string DiagnoseSearch() {
        var box=Physical(config.Dialog[0]);
        var area=Rectangle.Intersect(SystemInformation.VirtualScreen,Rectangle.Inflate(box,Radius,Radius));
        if(!area.Contains(box) || area.Width*(long)area.Height>200000) return "Search 校正範圍異常，無法診斷。";
        var fg=GetForegroundWindow();
        var center=new Point(box.X+box.Width/2,box.Y+box.Height/2);
        var root=GetAncestor(WindowFromPoint(center),2); // GA_ROOT
        string process="無法確認";
        try { process=Foreground(); }
        catch(InvalidOperationException) { process="未確認為 SecurView"; }
        string active=fg==IntPtr.Zero || root==IntPtr.Zero?"未知":root==fg?"是":"否";
        using(var image=Grab(area)) {
            if(GetForegroundWindow()!=fg) active="切換中";
            box.Offset(-area.Left,-area.Top);
            Point shift; double best;
            double origin=Nearby(image,box,config.SearchStamp,out shift,out best);
            string offset=!(best>0.92)?"找不到可信位置":shift.IsEmpty?"未偏移":
                String.Format("X {0:+0;-0;0}、Y {1:+0;-0;0} px",shift.X,shift.Y);
            return "目前  "+process+"    校正  "+config.DialogProcess+"    清單  "+config.ListProcess+
                "\r\n位於前景    按鈕  "+active+"    檢單欄  "+(InWindow(fg,config.Dialog[1])?"是":"否")+
                "\r\nSearch 原位 "+Score(origin)+"（須高於 92%）"+
                "\r\n附近 ±16 px 最佳 "+Score(best)+"，"+offset;
        }
    }
    IntPtr WaitFor(bool list,uint listPid=0) {
        for(int i=0;i<55;i++) {
            Pause(100);
            var window=GetForegroundWindow();
            string name;
            try { name=Foreground(); }
            catch(InvalidOperationException) {
                if(list) throw;
                throw new InvalidOperationException("搜尋視窗前景檢查失敗。\r\n"+DiagnoseSearch());
            }
            if(list ? name==config.ListProcess && Visible(config.List[0],config.LocalStamp) && window==GetForegroundWindow()
                    : DialogReady(window,name,listPid)) return window;
        }
        throw new Exception(list?"看不到 Local Search，請確認清單位置與校正相同。":"等待搜尋視窗逾時。\r\n"+DiagnoseSearch());
    }
    // Compare the visible text cells only in memory. A stable selection is not a search receipt.
    // null = ambiguous, empty = confirmed unselected, three stamps = one selected row.
    static byte[][] Selection(Bitmap table,LayoutData c) {
        Rectangle[] cells;
        try { cells=Locate(table,c,true); } catch(InvalidOperationException) { return null; }
        return cells.Select(box=>Stamp(table,box)).ToArray();
    }
    static bool StableUnselected(Bitmap first,Bitmap second,LayoutData c) {
        var again=Selection(second,c);
        if(again==null || again.Length!=0) return false;
        for(int i=2;i<=4;i++) {
            var cell=c.List[i];
            for(int y=0;y<first.Height;y+=2) for(int j=0;j<48;j++) {
                int x=cell.Left-c.List[1].Left+j*cell.Width/48;
                if(first.GetPixel(x,y)!=second.GetPixel(x,y)) return false;
            }
        }
        return true;
    }
    static byte[][] Selected(LayoutData c,IntPtr h) {
        var area=Physical(c.List[1]);
        using(var first=Grab(area)) {
            var prior=Selection(first,c);
            if(prior==null || prior.Length!=0) return prior;
            Pause(250);
            Guard(h);
            using(var second=Grab(area)) return StableUnselected(first,second,c)?prior:null;
        }
    }
    static bool Unchanged(byte[][] a,byte[][] b) {
        return a!=null && b!=null && a.Length==b.Length && a.Zip(b,(x,y)=>x.SequenceEqual(y)).All(v=>v);
    }
    static bool UpdatedTop(Bitmap table,LayoutData c,byte[][] prior,out string reason) {
        Rectangle[] cells;
        try { cells=Locate(table,c); }
        catch(InvalidOperationException) { reason="尚未辨識到唯一反白列。"; return false; }
        if(!TopRow(cells[0])) { reason="反白列不在第一列。"; return false; }
        if(Unchanged(prior,cells.Select(box=>Stamp(table,box)).ToArray())) {
            reason="第一列反白資料未變。"; return false;
        }
        reason="";
        return true;
    }
    void WaitForUpdatedTop(uint listPid,byte[][] prior) {
        Check(prior!=null,"搜尋前反白不明、多列反白或清單未穩定，未開片。");
        var timer=Stopwatch.StartNew();
        string reason="搜尋視窗尚未關閉或清單尚未顯示。";
        Pause(100);
        while(timer.ElapsedMilliseconds<6100) {
            var h=GetForegroundWindow();
            if(h!=IntPtr.Zero && ProcessId(h)==listPid && Foreground()==config.ListProcess
                && !Visible(config.Dialog[0],config.SearchStamp) && Visible(config.List[0],config.LocalStamp)) {
                Guard(h);
                using(var table=Grab(Physical(config.List[1]))) {
                    if(UpdatedTop(table,config,prior,out reason)) {
                        Guard(h);
                        return;
                    }
                }
            } else reason="搜尋視窗尚未關閉或清單未在前景。";
            Pause(50);
        }
        throw new InvalidOperationException("等待搜尋結果逾時，未開片。"+reason);
    }
    byte[][] Search(string order,bool opening) {
        var c=config;
        var h=GetForegroundWindow();
        string name=Foreground();
        Check(!Visible(c.Dialog[0],c.SearchStamp),"請先關閉搜尋對話框再試。");
        if(!Visible(c.List[0],c.LocalStamp)) {
            Check(fromViewer.Checked,"清單按鈕未辨識到。若從閱片畫面開始，請勾選自動按 G。");
            Check(name==c.ListProcess || name==c.ViewerProcess || Regex.IsMatch(name,@"^Lightbox$",RegexOptions.IgnoreCase),
                "無法確認閱片視窗，請先手動按 G 顯示清單。");
            Key(h,71);
        }
        h=WaitFor(true);
        uint listPid=ProcessId(h);
        var prior=Selected(c,h);
        Guard(h);
        Click(h,c.List[0],c.LocalStamp);
        h=WaitFor(false,listPid);
        Pause(150);
        var input=Physical(c.Dialog[1]);
        Check(DialogReady(h,Foreground(),listPid),"搜尋視窗改變。");
        using(var blank=Grab(input)) Check(Blank(blank,new Rectangle(Point.Empty,blank.Size)),"檢單欄不是空白，已停止。");
        Key(h,9);
        Pause(75);
        Check(DialogReady(h,Foreground(),listPid),"搜尋視窗改變。");
        TypeAcc(order,Control.IsKeyLocked(Keys.CapsLock),(key,shift)=>Key(h,key,shift),Pause);
        Pause(150);
        Guard(h);
        using(var text=Grab(input))
            Check(HasInput(text,new Rectangle(Point.Empty,text.Size)),"檢單號欄未偵測到文字，未按 Search。請檢查英文輸入法及 Tab 焦點。");
        Guard(h);
        Check(DialogReady(h,Foreground(),listPid),"搜尋視窗改變，未按 Search。");
        Click(h,c.Dialog[0],c.SearchStamp);
        if(opening) WaitForUpdatedTop(listPid,prior);
        else {
            Pause(600);
            WaitFor(true);
            Check(!Visible(c.Dialog[0],c.SearchStamp),"搜尋視窗尚未關閉。");
        }
        return prior;
    }
    static bool TopRow(Rectangle cell) {
        return cell.Top>=0 && cell.Top<=Math.Max(2,cell.Height/3);
    }
    static bool CanOpen(byte[][] prior,byte[][] current,Rectangle row,string expected,string first,string second) {
        return TopRow(row) && prior!=null && (prior.Length==0 || prior.Length==3)
            && current!=null && current.Length==3 && !Unchanged(prior,current)
            && ValidId(expected) && first==expected && second==expected;
    }
    bool ViewerReady() {
        return config.Viewer!=null && config.Viewer.Length==2 && !String.IsNullOrEmpty(config.ViewerProcess)
            && config.Viewer.All(r=>r.Width>=15 && r.Height>=8 && config.Desktop.Contains(Physical(r)));
    }
    static bool ViewerMatch(string[] expected,string[] reading) {
        return ValidId(reading[0]) && expected[0]==reading[0] && Date(expected[2])!="" && Date(expected[2])==Date(reading[1]);
    }
    bool ViewerVisible(IntPtr h) {
        if(h==IntPtr.Zero || GetForegroundWindow()!=h || config.Desktop!=SystemInformation.VirtualScreen ||
            Foreground()!=config.ViewerProcess || Visible(config.List[0],config.LocalStamp)) return false;
        foreach(var r in config.Viewer) {
            var box=Physical(r);
            var center=new Point(box.Left+box.Width/2,box.Top+box.Height/2);
            if(ProcessId(WindowFromPoint(center))!=ProcessId(h)) return false;
        }
        return true;
    }
    string VerifyViewer(string[] expected) {
        var clock=Stopwatch.StartNew();
        string[] previousRead=null;
        IntPtr last=IntPtr.Zero;
        string reason="未確認已切換到校正的影像版面。";
        while(clock.ElapsedMilliseconds<10000) {
            Pause(300);
            var h=GetForegroundWindow();
            if(!ViewerVisible(h)) { previousRead=null; continue; }
            Guard(h);
            string[] reading=new string[2];
            using(var pidImage=Grab(Physical(config.Viewer[0])))
            using(var dateImage=Grab(Physical(config.Viewer[1]))) {
                reading[0]=Read(pidImage,new Rectangle(Point.Empty,pidImage.Size));
                reading[1]=Read(dateImage,new Rectangle(Point.Empty,dateImage.Size));
            }
            Guard(h);
            Check(ViewerVisible(h),"影像版面改變，無法完成核對。");
            string details="\r\n預期  "+expected[0]+"  "+expected[2]+"\r\n影像  "+reading[0]+"  "+reading[1];
            bool readable=ValidId(reading[0]) && Date(reading[1])!="";
            reason=(readable?"未取得兩次穩定讀值。":"病歷號或攝影日期無法辨識。")+details;
            if(readable && previousRead!=null && last==h && previousRead.SequenceEqual(reading)) {
                Check(ViewerMatch(expected,reading),"影像病歷號或攝影日期不符。"+details);
                return "影像 PID 與攝影日期相符，請人工確認。"+details;
            }
            previousRead=reading; last=h;
        }
        throw new InvalidOperationException(reason);
    }
    static bool SameRow(Bitmap table,LayoutData c,Rectangle[] cells,byte[][] stamps) {
        var now=Locate(table,c);
        return cells.SequenceEqual(now) && Unchanged(stamps,now.Select(box=>Stamp(table,box)).ToArray());
    }
    // In-memory diagnostics only. A returned mouse_event does not confirm that the viewer opened.
    sealed class OpenTrace {
        public bool AtTarget;
        public int Clicks;
        public string Summary() {
            string position=AtTarget?"指標已到目標列":"未確認指標到位";
            string clicks=Clicks==0?"第一下尚未送出":Clicks==1?"第一下已送出，第二下尚未送出":"兩下均已送出";
            return position+"，"+clicks+"。";
        }
    }
    static void ClickPair(OpenTrace trace,System.Action verifyRow,System.Action guardTarget,
        System.Action click,System.Action wait,int limit) {
        // The first click can clear the highlight. Check the three OCR cell snapshots before it.
        verifyRow();
        guardTarget();
        var clock=Stopwatch.StartNew();
        click();
        trace.Clicks++;
        wait();
        guardTarget();
        Check(clock.ElapsedMilliseconds<limit,"雙擊逾時，已停止。");
        click();
        trace.Clicks++;
    }
    void OpenRow(IntPtr h,Rectangle[] cells,byte[][] stamps,OpenTrace trace) {
        var c=config;
        var bounds=Physical(c.List[1]);
        var cell=cells[0];
        var point=new Point(bounds.Left+cell.Left+cell.Width/2,bounds.Top+cell.Top+cell.Height/2);
        Guard(h);
        Check(bounds.Contains(point) && SetCursorPos(point.X,point.Y),"反白列滑鼠定位失敗。");
        trace.AtTarget=Cursor.Position==point;
        Pause(100);
        ClickPair(trace,delegate {
            Guard(h);
            using(var table=Grab(bounds))
                Check(SameRow(table,c,cells,stamps),"反白位置或內容改變，停止點擊。");
        },delegate {
            Guard(h);
            trace.AtTarget|=Cursor.Position==point;
            Check(config.Desktop==SystemInformation.VirtualScreen && Foreground()==c.ListProcess &&
                Visible(c.List[0],c.LocalStamp),"清單視窗已改變，停止點擊。");
            Guard(h);
            Check(Cursor.Position==point && GetAncestor(WindowFromPoint(point),2)==h,
                "滑鼠位置改變或反白列被遮住，停止點擊。");
        },delegate {
            mouse_event(2,0,0,0,UIntPtr.Zero); mouse_event(4,0,0,0,UIntPtr.Zero);
        },delegate { Pause(50); },SystemInformation.DoubleClickTime);
    }
    string Result(string[] expected,byte[][] prior,bool requested) {
        var c=config;
        var h=GetForegroundWindow();
        Check(Foreground()==c.ListProcess && Visible(c.List[0],c.LocalStamp),"請讓 Patient List 位於前景，且不要遮住 Local Search。");
        string[] first,second;
        Rectangle[] original=null;
        byte[][] originalStamps=null;
        using(var table=Grab(Physical(c.List[1]))) {
            if(requested) {
                original=Locate(table,c);
                Check(TopRow(original[0]),"唯一反白列不在第一列，未開片。請確認清單框上緣對齊第一筆資料。");
                originalStamps=original.Select(box=>Stamp(table,box)).ToArray();
                first=new[]{Read(table,original[0])};
            } else first=Extract(table,c);
        }
        Pause(requested?100:350);
        Guard(h);
        Check(Visible(c.List[0],c.LocalStamp),"清單已改變。");
        Rectangle[] cells;
        byte[][] stamps;
        using(var table=Grab(Physical(c.List[1]))) {
            cells=Locate(table,c);
            second=requested?new[]{Read(table,cells[0])}:cells.Select(box=>Read(table,box)).ToArray();
            stamps=cells.Select(box=>Stamp(table,box)).ToArray();
        }
        Guard(h);
        if(!requested) {
            Check(first[0]==second[0] && String.Equals(first[1],second[1],StringComparison.OrdinalIgnoreCase)
                && first[2]==second[2],"兩次讀值不一致，請等畫面穩定後按「只核對」。");
            return Report(expected,second,Unchanged(prior,stamps));
        }
        Check(ViewerReady(),"尚未校正初始影像版面，未開片。");
        Check(original.SequenceEqual(cells),"反白列移動，未開片。");
        Check(Unchanged(originalStamps,stamps),"兩次核對之間反白列內容改變，未開片。");
        Check(prior!=null,"搜尋前反白不明、多列反白或清單未穩定，未開片。");
        Check(!Unchanged(prior,stamps),"反白資料未變，未開片。");
        Check(CanOpen(prior,stamps,cells[0],expected[0],first[0],second[0]),
            "第一列 PID 核對失敗，未開片。\r\n預期 "+expected[0]+"  兩次讀值 "+first[0]+" / "+second[0]);
        var trace=new OpenTrace();
        try {
            OpenRow(h,cells,stamps,trace);
            CheckSequence();
        } catch(Exception ex) {
            string reason=ex is OperationCanceledException?"已取消，請查看目前畫面。":ex.Message;
            throw new InvalidOperationException(trace.Summary()+"\r\n"+reason,ex);
        }
        try { return VerifyViewer(expected); }
        catch(Exception ex) {
            throw new InvalidOperationException("已送出雙擊，影像未核對通過。請暫停判讀並人工確認。\r\n"+ex.Message,ex);
        }
    }
    TextBox pid=new TextBox(), order=new TextBox(), date=new TextBox();
    Label status=new Label(), message=new Label();
    CheckBox consent=new CheckBox(), fromViewer=new CheckBox(), autoOpen=new CheckBox();
    Button dialog,run,verify,listen,viewer;
    const string Prefix="MAMMO_SEARCH_V1:";
    readonly HashSet<string> seen=new HashSet<string>();
    readonly System.Windows.Forms.Timer poll=new System.Windows.Forms.Timer{Interval=100};
    readonly NotifyIcon notice=new NotifyIcon{Icon=SystemIcons.Information,Text="Local Search 測試接收"};
    uint previous;
    static string[] Decode(string text,HashSet<string> used,long now) {
        if(!text.StartsWith(Prefix,StringComparison.Ordinal)) return null;
        var fields=text.Substring(Prefix.Length).Split('|');
        Check(fields.Length==5 && Regex.IsMatch(fields[0],@"\A[0-9a-f]{32}\z"),"傳送格式錯誤。");
        if(!used.Add(fields[0])) return null;
        long ticks;
        Check(long.TryParse(fields[1],NumberStyles.None,CultureInfo.InvariantCulture,out ticks)
            && Math.Abs(now-ticks)<=TimeSpan.TicksPerMinute*10,"訊息過期或兩機時間相差超過 10 分鐘。");
        Check(ValidId(fields[2]) && ValidId(fields[3]) && fields[4]!="" && Date(fields[4])==fields[4],"病歷號、檢單號或日期格式無效。");
        return new[]{fields[2],fields[3],fields[4]};
    }
    void StopListening() {
        poll.Stop(); notice.Visible=false; fromViewer.Checked=false; autoOpen.Checked=false;
        Text="Mammo Soon   /   Local Search 離線測試";
        UpdateState();
    }
    void Listen() {
        try {
            Check(consent.Checked,"請先確認使用測試個案。");
            Check(!autoOpen.Checked || ViewerReady(),"請先完成第 3 步初始版面校正。");
            InitOcr();
            previous=GetClipboardSequenceNumber();
            string old=Clipboard.GetText();
            Check(previous!=0 && previous==GetClipboardSequenceNumber(),"剪貼簿忙碌，請再試。");
            if(old.StartsWith(Prefix,StringComparison.Ordinal) && old.Length>=Prefix.Length+32)
                seen.Add(old.Substring(Prefix.Length,32));
            consent.Checked=false;
            message.ForeColor=ForeColor;
            message.Text="等待右機傳送。還原視窗即停止接收。";
            Text=autoOpen.Checked?"接收中（自動雙擊） / 還原停止":"接收中   /   還原停止";
            WindowState=FormWindowState.Minimized;
            notice.Visible=true; poll.Start();
        } catch(Exception ex) { message.Text="停止  "+ex.Message; }
    }
    void Receive() {
        if(!poll.Enabled || receiving.HasValue) return;
        if(WindowState!=FormWindowState.Minimized || GetAsyncKeyState(27)<0) {
            StopListening(); WindowState=FormWindowState.Normal; return;
        }
        uint seq=GetClipboardSequenceNumber();
        if(seq==0 || seq==previous) return;
        try {
            string text;
            try { text=Clipboard.GetText(); } catch(ExternalException) { return; }
            if(seq!=GetClipboardSequenceNumber() || !poll.Enabled) return;
            previous=seq;
            var expected=Decode(text,seen,DateTime.UtcNow.Ticks);
            if(expected==null) return;
            receiving=seq;
            Check(config.Desktop==SystemInformation.VirtualScreen,"螢幕配置已變更，請重新校正。");
            pid.Text=expected[0]; order.Text=expected[1]; date.Text=expected[2];
            var prior=Search(expected[1],autoOpen.Checked);
            string result=Result(expected,prior,autoOpen.Checked);
            CheckSequence();
            message.ForeColor=autoOpen.Checked?Color.DarkGreen:ForeColor;
            message.Text=result;
            notice.ShowBalloonTip(4000,"Local Search",result.Split('\r')[0],ToolTipIcon.Info);
        } catch(Exception ex) {
            StopListening();
            message.ForeColor=Color.DarkRed;
            message.Text=ex is OperationCanceledException?"已取消，請檢查畫面。":"接收停止  "+ex.Message;
            WindowState=FormWindowState.Normal; Activate();
        } finally { receiving=null; }
    }
    void UpdateState() {
        bool list=config.List!=null && config.Desktop==SystemInformation.VirtualScreen;
        bool both=list && config.Dialog!=null;
        status.Text=both?"清單與搜尋視窗已校正":list?"清單已校正，請手動開啟空白 Local Search":"請先開啟 Patient List 並反白一筆測試個案";
        if(both) status.Text+=ViewerReady()?"，初始版面已校正":"，自動開片前請校正初始版面";
        dialog.Enabled=list; verify.Enabled=list; viewer.Enabled=run.Enabled=listen.Enabled=both;
    }
    void Action(int step) {
        string[] expected={pid.Text.Trim(),order.Text.Trim(),date.Text.Trim()};
        message.Text="";
        message.ForeColor=ForeColor;
        try {
            if(step==4) InitOcr();
            if(step==2 || step==3) {
                Check(ValidId(expected[0]) && ValidId(expected[1]) && Date(expected[2])!="",
                    "請填齊測試 PID、檢單號（半形英數及連字號）、攝影日期 yyyy-MM-dd。");
                InitOcr();
            }
            if(step==3) Check(consent.Checked,"請先確認使用測試個案。");
            if(step==3 && autoOpen.Checked) Check(ViewerReady(),"請先完成第 3 步初始版面校正。");
            consent.Checked=false;
            if(step!=0) Check(config.Desktop==SystemInformation.VirtualScreen,"螢幕配置已變更，請重新校正。");
            WindowState=FormWindowState.Minimized;
            Pause(4000);
            if(step==4) Calibrate(step);
            else if(step<2) {
                Calibrate(step);
                message.Text=step==0?"清單已儲存。請繼續校正搜尋視窗。":"已儲存。請手動取消搜尋視窗，再回到清單。";
            } else {
                var prior=step==3?Search(expected[1],autoOpen.Checked):null;
                message.Text=Result(expected,prior,step==3 && autoOpen.Checked);
                if(step==3 && autoOpen.Checked) message.ForeColor=Color.DarkGreen;
            }
        } catch(OperationCanceledException) { message.Text="已取消，請查看目前畫面。"; }
          catch(Exception ex) { message.ForeColor=Color.DarkRed; message.Text="停止  "+ex.Message; }
        finally { receiving=null; fromViewer.Checked=false; WindowState=FormWindowState.Normal; Activate(); UpdateState(); }
    }
    Button AddButton(Control parent,string caption,int step) {
        var b=new Button{Text=caption,AutoSize=true,Padding=new Padding(8,4,8,4),BackColor=Color.White};
        b.Click+=delegate { Action(step); }; parent.Controls.Add(b); return b;
    }
    void Field(Control parent,string label,TextBox t) {
        var line=new FlowLayoutPanel{AutoSize=true,WrapContents=false};
        line.Controls.Add(new Label{Text=label,Width=205,Height=32,TextAlign=ContentAlignment.MiddleLeft});
        t.Width=290; line.Controls.Add(t); parent.Controls.Add(line);
    }
    public LocalSearchTrial() {
        Text="Mammo Soon   /   Local Search 離線測試";
        Font=new Font("Microsoft JhengHei UI",11);
        StartPosition=FormStartPosition.CenterScreen; FormBorderStyle=FormBorderStyle.FixedSingle;
        MaximizeBox=false; AutoSize=true; AutoSizeMode=AutoSizeMode.GrowAndShrink;
        BackColor=Color.FromArgb(239,245,247); ForeColor=Color.FromArgb(26,53,72);
        var root=new FlowLayoutPanel{AutoSize=true,FlowDirection=FlowDirection.TopDown,WrapContents=false,Padding=new Padding(18)};
        Controls.Add(root);
        root.Controls.Add(new Label{Text="Local Search   /   搜尋與核對",Font=new Font(Font,FontStyle.Bold),AutoSize=true});
        root.Controls.Add(new Label{AutoSize=true,Text="手動操作有 4 秒切回 SecurView。按住 Esc 中止。\n檢單號以鍵盤輸入，請切換為英文輸入法。\n接收模式收到檢單立即搜尋，請保持清單或閱片視窗在前景。",Margin=new Padding(3,10,3,10)});
        status.AutoSize=true; root.Controls.Add(status);
        var bar=new FlowLayoutPanel{AutoSize=true,WrapContents=false};
        root.Controls.Add(bar);
        AddButton(bar,"1   校正清單",0); dialog=AddButton(bar,"2   校正搜尋視窗",1);
        viewer=AddButton(bar,"3   校正初始版面",4);
        Field(root,"測試病歷號",pid); Field(root,"影像檢單號",order); Field(root,"攝影日  yyyy-MM-dd",date);
        fromViewer.Text="從閱片畫面開始時自動按 G（清單已顯示則跳過）"; fromViewer.AutoSize=true; root.Controls.Add(fromViewer);
        autoOpen.Text="第一列反白且 PID 相符時自動開片，再核對影像 PID 和日期";
        autoOpen.AutoSize=true; root.Controls.Add(autoOpen);
        consent.Text="已確認為測試個案，沒有進行中的判讀或編輯"; consent.AutoSize=true; root.Controls.Add(consent);
        var buttons=new FlowLayoutPanel{AutoSize=true,WrapContents=false};
        root.Controls.Add(buttons);
        verify=AddButton(buttons,"只核對反白列",2);
        run=AddButton(buttons,"搜尋並核對",3);
        run.BackColor=Color.FromArgb(0,102,105); run.ForeColor=Color.White;
        listen=new Button{Text="啟用剪貼簿接收（免填三欄，還原視窗停止）",AutoSize=true,Padding=new Padding(8,4,8,4)};
        root.Controls.Add(listen);
        listen.Click+=delegate { Listen(); };
        poll.Tick+=delegate { Receive(); };
        Resize+=delegate { if(poll.Enabled && WindowState!=FormWindowState.Minimized) StopListening(); };
        Disposed+=delegate { poll.Dispose(); notice.Dispose(); };
        message.UseMnemonic=false;
        message.AutoSize=true; message.MaximumSize=new Size(540,0); message.MinimumSize=new Size(510,85);
        message.Padding=new Padding(8); message.BackColor=Color.White; root.Controls.Add(message);
        if(File.Exists(path)) try {
            using(var file=File.OpenRead(path)) config=(LayoutData)new XmlSerializer(typeof(LayoutData)).Deserialize(file);
        } catch { message.Text="無法載入校正，請重新框選。"; }
        UpdateState();
    }
    public static void ShowTrial() {
        IntPtr old=SetThreadDpiAwarenessContext(new IntPtr(-4));
        try { Application.EnableVisualStyles(); using(var f=new LocalSearchTrial()) f.ShowDialog(); }
        finally { if(old!=IntPtr.Zero) SetThreadDpiAwarenessContext(old); }
    }

    // Synthetic, off-screen checks only. Never inject keys or read the desktop.
    public static string Test() {
        InitOcr();
        var c=new LayoutData{List=new[]{new Rectangle(0,0,50,20),new Rectangle(0,0,550,180),
            new Rectangle(5,61,145,28),new Rectangle(160,61,190,28),new Rectangle(360,61,180,28)}};
        Check(Unchanged(new[]{new byte[]{1}},new[]{new byte[]{1}}) && !Unchanged(null,null)
            && !Unchanged(new[]{new byte[]{1}},new[]{new byte[]{2}}),"stale");
        c.ListProcess="TestList"; c.DialogProcess="TestDialog";
        Check(AllowedDialog(c,"testdialog",2,1,2) && AllowedDialog(c,"TestList",1,1,1)
            && AllowedDialog(c,"TestOwned",3,1,1) && !AllowedDialog(c,"TestOther",4,1,4)
            && !AllowedDialog(c,"TestList",5,1,5) && !AllowedDialog(c,"TestDialog",2,0,0),"dialog process");
        string[] expected={"0012345","123456789","2026-12-17"};
        var used=new HashSet<string>();
        long now=DateTime.UtcNow.Ticks;
        string packet=Environment.GetEnvironmentVariable("MAMMO_SYNTHETIC_TEST_PACKET") ??
            Prefix+Guid.NewGuid().ToString("N")+"|"+now+"|"+String.Join("|",expected);
        Check(Decode(packet,used,now).SequenceEqual(expected) && Decode(packet,used,now)==null
            && Decode("MAMMO_HELPER_V1:other",used,now)==null,"clipboard");
        long sentAt=long.Parse(packet.Split('|')[1],CultureInfo.InvariantCulture);
        foreach(int direction in new[]{-1,1}) {
            foreach(int minutes in new[]{5,10})
                Check(Decode(packet,new HashSet<string>(),sentAt+direction*minutes*TimeSpan.TicksPerMinute).SequenceEqual(expected),"clock skew");
            bool expired=false;
            try { Decode(packet,new HashSet<string>(),sentAt+direction*(10*TimeSpan.TicksPerMinute+1)); }
            catch(InvalidOperationException) { expired=true; }
            Check(expired,"clock limit");
        }
        foreach(string bad in new[]{packet+"|extra",packet.Replace("0012345","*"),packet.Replace("2026-12-17","2026-13-17")}) {
            bool stopped=false;
            try { Decode(bad,new HashSet<string>(),now); }
            catch(InvalidOperationException) { stopped=true; }
            Check(stopped,"invalid packet");
        }
        foreach(bool caps in new[]{false,true}) {
            var codes=new List<byte>(); var shifts=new List<bool>(); var delays=new List<int>();
            TypeAcc("Ox-001",caps,(key,shift)=>{codes.Add(key); shifts.Add(shift);},delays.Add);
            Check(codes.SequenceEqual(new byte[]{79,88,189,48,48,49}) &&
                shifts.SequenceEqual(new[]{!caps,caps,false,false,false,false}) &&
                delays.Count==6 && delays.All(ms=>ms==5),"keyboard input");
            bool invalid=false;
            try { TypeAcc("AB*",caps,(key,shift)=>codes.Add(key),delays.Add); }
            catch(InvalidOperationException) { invalid=true; }
            Check(invalid && codes.Count==6,"invalid input blocked");
        }
        var trace=new OpenTrace();
        Check(trace.Summary().Contains("未確認指標到位"),"before move");
        trace.AtTarget=true;
        Check(trace.Summary().Contains("指標已到目標列，第一下尚未送出"),"before first click");
        trace.Clicks++;
        Check(trace.Summary().Contains("第一下已送出，第二下尚未送出"),"before second click");
        trace.Clicks++;
        Check(trace.Summary().Contains("兩下均已送出"),"after second click");
        foreach(string scenario in new[]{"clear","bad row","target changed","timeout"}) {
            var pair=new OpenTrace();
            int sent=0,guards=0;
            bool stopped=false;
            try {
                ClickPair(pair,delegate { Check(sent==0 && scenario!="bad row","selection"); },
                    delegate { guards++; Check(sent==0 || scenario!="target changed","target"); },
                    delegate { sent++; },delegate {},scenario=="timeout"?0:10000);
            } catch(InvalidOperationException) { stopped=true; }
            int count=scenario=="clear"?2:scenario=="bad row"?0:1;
            Check(sent==count && pair.Clicks==count && guards==(count==0?0:2) && stopped==(count!=2),scenario);
        }
        Check(!ValidId("1*") && !ValidId("1\t") && !ValidId("") && !ValidId("1+2"),"validation");
        var sampleOrder=new[]{"A001","OX-1234","2026-12-17"};
        var lower=new[]{"A001","ox-1234","20261217"};
        Check(Match(sampleOrder,lower) && SameOrder("OX-1234001","ox-1234") &&
            !SameOrder("OX-1234","0x-1234") && !SameOrder("OX-1234","〇x-1234") &&
            !SameOrder("OX-1234","ox-1235") && !Match(sampleOrder,new[]{"a001","ox-1234","20261217"}),"accession case");
        Check(Report(sampleOrder,lower,false).Contains("忽略大小寫") &&
            Report(sampleOrder,lower,true).Contains("無法確認本次命中") &&
            Report(sampleOrder,new[]{"A001","〇x-1234",""},false).Contains("U+3007") &&
            Report(sampleOrder,new[]{"A001","0x-1234",""},false).Contains("U+0030"),"field diagnostics");
        Check(!Match(expected,new[]{"12345",expected[1],expected[2]}) &&
            !Match(expected,new[]{expected[0],"987654321",expected[2]}) &&
            !Match(expected,new[]{expected[0],expected[1],"2026-12-16"}) &&
            Match(expected,new[]{expected[0],expected[1]+"001","20261217"}),"identity");
        using(var img=new Bitmap(550,180))
        using(var font=new Font("Arial",16,FontStyle.Regular,GraphicsUnit.Pixel))
        using(var g=Graphics.FromImage(img)) {
            g.Clear(Color.LightBlue);
            g.FillRectangle(Brushes.MidnightBlue,0,60,550,30);
            for(int i=0;i<3;i++) g.DrawString(expected[i],font,Brushes.White,c.List[i+2].X+4,66);
            g.Flush();
            c.Highlight=Shade(img,c.List[2]);
            var stamp=Stamp(img,c.List[2]); Check(Similar(stamp,stamp) && !Similar(stamp,new byte[stamp.Length]),"stamp");
            Point delta; double best;
            var box=c.List[2];
            using(var sample=img.Clone(new Rectangle(0,45,166,60),img.PixelFormat)) {
                box.Offset(0,-45);
                Check(Nearby(sample,box,stamp,out delta,out best)>0.999 && delta.IsEmpty,"aligned");
                box.Offset(5,-7);
                Check(Nearby(sample,box,stamp,out delta,out best)<0.92 && best>0.999 && delta==new Point(-5,7),"offset");
                using(var blank=Graphics.FromImage(sample)) blank.Clear(Color.White);
                Check(double.IsNaN(Nearby(sample,box,stamp,out delta,out best)) && double.IsNaN(best),"low contrast");
            }

            var values=Extract(img,c);
            Check(Match(expected,values),"OCR: "+string.Join(" | ",values));
            var cells=Locate(img,c);
            var stamps=cells.Select(region=>Stamp(img,region)).ToArray();
            var prior=stamps.Select(s=>(byte[])s.Clone()).ToArray();
            prior[0][0]^=1;
            var top=cells[0]; top.Y=0;
            var next=top; next.Y=top.Height;
            string id=values[0];
            Check(SameRow(img,c,cells,stamps) && CanOpen(prior,stamps,top,expected[0],id,id)
                && !CanOpen(prior,stamps,next,expected[0],id,id)
                && !CanOpen(null,stamps,top,expected[0],id,id)
                && !CanOpen(stamps,stamps,top,expected[0],id,id)
                && !CanOpen(prior,stamps,top,expected[0],"",id)
                && !CanOpen(prior,stamps,top,expected[0],id,"12345"),"first row PID guard");
            Check(ViewerMatch(expected,new[]{id,values[2]}) && ViewerMatch(expected,new[]{id,"20261217"})
                && !ViewerMatch(expected,new[]{"12345",values[2]})
                && !ViewerMatch(expected,new[]{id,"2026-12-16"})
                && !ViewerMatch(expected,new[]{id,""}),"viewer PID/date");
            using(var firstRow=img.Clone(new Rectangle(0,60,550,120),img.PixelFormat)) {
                var located=Locate(firstRow,c)[0];
                Check(TopRow(located) && Read(firstRow,located)==id,"first row OCR");
                string reason;
                Check(!UpdatedTop(img,c,prior,out reason) && !UpdatedTop(firstRow,c,stamps,out reason)
                    && UpdatedTop(firstRow,c,prior,out reason) && UpdatedTop(firstRow,c,new byte[0][],out reason),
                    "wait for a changed first row");
                using(var drawing=Graphics.FromImage(firstRow))
                    drawing.FillRectangle(Brushes.MidnightBlue,0,60,550,30);
                Check(!UpdatedTop(firstRow,c,prior,out reason),"ambiguous first row");
            }
            Check(!SameRow(img,c,cells,prior),"changed row");
            var shifted=(Rectangle[])cells.Clone(); shifted[0].Offset(0,1);
            Check(!SameRow(img,c,shifted,stamps),"moved row");
            g.FillRectangle(Brushes.MidnightBlue,0,120,550,30);
            g.Flush();
            bool rejected=false;
            try { Locate(img,c); } catch(InvalidOperationException) { rejected=true; }
            Check(rejected && Selection(img,c)==null,"multiple");
            g.Clear(Color.LightBlue);
            for(int i=0;i<3;i++) g.DrawString(expected[i],font,Brushes.Black,c.List[i+2].X+4,66);
            g.Flush();
            var none=Selection(img,c);
            using(var copy=new Bitmap(img)) {
                Check(StableUnselected(img,copy,c),"stable list");
                copy.SetPixel(c.List[2].Left,10,Color.Black);
                Check(!StableUnselected(img,copy,c),"changing list");
            }
            Check(none!=null && none.Length==0 && CanOpen(none,stamps,top,expected[0],id,id)
                && !CanOpen(none,none,top,expected[0],id,id)
                && !CanOpen(none,stamps,top,sampleOrder[0],id,id),"unselected transition");
            g.FillRectangle(Brushes.MidnightBlue,0,120,150,22); g.Flush();
            Check(Selection(img,c)==null,"partial highlight");
            g.Clear(Color.White); g.Flush();
            Check(Selection(img,c)==null,"blank list");
            rejected=false;
            try { Locate(img,c); } catch(InvalidOperationException) { rejected=true; }
            Check(rejected && Blank(img,c.List[2]) && !HasInput(img,c.List[2]),"empty");
            g.FillRectangle(Brushes.Black,166,65,2,18); g.Flush();
            Check(!HasInput(img,c.List[3]),"caret only");
            g.Clear(Color.White);
            g.DrawString(expected[1],font,Brushes.Black,166,65); g.Flush();
            Check(!Blank(img,c.List[3]) && HasInput(img,c.List[3]),"input");
        }
        using(var ms=new MemoryStream()) {
            var xml=new XmlSerializer(typeof(LayoutData)); xml.Serialize(ms,c); ms.Position=0;
            var legacy=(LayoutData)xml.Deserialize(ms);
            Check(legacy.List.SequenceEqual(c.List) && legacy.Viewer==null,"legacy config");
            legacy.Viewer=new[]{c.List[2],c.List[4]}; legacy.ViewerProcess="TestViewer";
            ms.SetLength(0); xml.Serialize(ms,legacy); ms.Position=0;
            var saved=(LayoutData)xml.Deserialize(ms);
            Check(saved.Viewer.SequenceEqual(legacy.Viewer) && saved.ViewerProcess=="TestViewer","viewer config");
        }
        using(var form=new LocalSearchTrial()) { Check(form.Controls.Count>0,"UI"); }
        return "PASS: offline Windows OCR, first row PID, viewer PID/date, selection, clipboard, calibration. No desktop input.";
    }
}
'@
$provider = New-Object Microsoft.CSharp.CSharpCodeProvider
$compiled = $provider.CompileAssemblyFromSource($cp, [string[]]@($src))
if ($compiled.Errors.HasErrors) { throw ($compiled.Errors -join [Environment]::NewLine) }
$trial = $compiled.CompiledAssembly.GetType('LocalSearchTrial')
if ($SelfTest) { $trial::Test() } else { $trial::ShowTrial() }

