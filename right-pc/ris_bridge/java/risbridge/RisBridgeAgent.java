package risbridge;

import java.awt.AWTEvent;
import java.awt.Component;
import java.awt.Container;
import java.awt.Dimension;
import java.awt.EventQueue;
import java.awt.Frame;
import java.awt.KeyboardFocusManager;
import java.awt.Label;
import java.awt.Point;
import java.awt.TextComponent;
import java.awt.Toolkit;
import java.awt.Window;
import java.awt.event.InputEvent;
import java.awt.event.InputMethodEvent;
import java.awt.event.KeyEvent;
import java.awt.event.MouseEvent;
import java.io.BufferedReader;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.io.PrintWriter;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.security.AccessController;
import java.security.PrivilegedAction;
import java.security.SecureRandom;
import java.text.AttributedCharacterIterator;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import javax.swing.AbstractButton;
import javax.swing.JButton;
import javax.swing.JComboBox;
import javax.swing.JComponent;
import javax.swing.JEditorPane;
import javax.swing.JLabel;
import javax.swing.JOptionPane;
import javax.swing.JTabbedPane;
import javax.swing.JTable;
import javax.swing.JTextArea;
import javax.swing.JTextPane;
import javax.swing.SwingUtilities;
import javax.swing.border.Border;
import javax.swing.border.CompoundBorder;
import javax.swing.border.TitledBorder;
import javax.swing.text.Document;
import javax.swing.text.JTextComponent;

/**
 * Pure Java 1.4.2 Assistive Technology bridge for Swing/AWT RIS clients.
 * - Loaded automatically by JRE 1.4.2 via lib/accessibility.properties.
 * - Listens ONLY on 127.0.0.1 ephemeral port with random per-session token.
 * - Never blocks or crashes the host RIS application.
 */
public class RisBridgeAgent {

    private static final int AGENT_VERSION = 11;
    private static boolean started = false;
    private static boolean queuePushed = false;
    private static final Object START_LOCK = new Object();
    private final Object pacsLock = new Object();

    private static final String[] PATIENT_LABELS = new String[] {
        "\u75c5\u6b77\u865f", // 病歷號
        "\u75c5\u6b77\u78bc", // 病歷碼
        "chart",
        "mrn",
        "patient id",
        "pat id",
        "patientid"
    };

    private static final String[] ACCESSION_LABELS = new String[] {
        "\u6aa2\u67e5\u55ae\u865f", // 檢查單號
        "\u7533\u8acb\u55ae\u865f", // 申請單號
        "\u6d41\u6c34\u865f",     // 流水號
        "\u55ae\u865f",         // 單號
        "accession",
        "order no",
        "exam no",
        "acc no"
    };

    private String authToken;
    private File stateFile;
    private ServerSocket serverSocket;

    // Synced PACS state (in-memory only, pushed by Python Guard)
    private long lastPacsSyncMs = 0L;
    private boolean pacsConnected = false;
    private String[] pacsPatientIds = new String[0];
    private String[] pacsNormPatientIds = new String[0];
    private String[] pacsAccessions = new String[0];
    private String[] pacsNormAccessions = new String[0];
    private String[] pacsStudyDates = new String[0];
    private String configuredPatientPath = "";
    private String configuredAccessionPath = "";
    private boolean interceptEnabled = true;
    private boolean checkAccession = true;

    // Report edit & interception telemetry
    private volatile long lastReportEditMs = 0L;
    private volatile int reportEditCount = 0;
    private volatile int interceptCount = 0;
    private volatile long lastInterceptMs = 0L;
    private volatile String lastInterceptAction = "";
    private volatile String lastInterceptDecision = "";

    public RisBridgeAgent() {
        try {
            synchronized (START_LOCK) {
                if (started) {
                    return;
                }
                started = true;
            }
            AccessController.doPrivileged(new PrivilegedAction() {
                public Object run() {
                    startServerThread();
                    return null;
                }
            });
        } catch (Throwable ignored) {
            // Never interfere with host JVM startup
        }
    }

    private void startServerThread() {
        try {
            this.authToken = generateToken(16);
            String statePath = System.getProperty("risbridge.stateFile");
            if (statePath == null || statePath.trim().length() == 0) {
                String tmp = System.getProperty("java.io.tmpdir");
                if (tmp == null) {
                    tmp = ".";
                }
                if (!tmp.endsWith(File.separator)) {
                    tmp = tmp + File.separator;
                }
                statePath = tmp + "infinitt_ris_bridge.json";
            }
            this.stateFile = new File(statePath);

            this.serverSocket = new ServerSocket(0, 16, InetAddress.getByName("127.0.0.1"));
            int port = this.serverSocket.getLocalPort();
            writeStateFile(port, this.authToken);

            final File hookFile = this.stateFile;
            final String hookToken = this.authToken;
            Runtime.getRuntime().addShutdownHook(new Thread(new Runnable() {
                public void run() {
                    cleanupStateFile(hookFile, hookToken);
                }
            }, "RisBridge-Cleanup"));

            Thread t = new Thread(new Runnable() {
                public void run() {
                    acceptLoop();
                }
            }, "RisBridge-Server");
            t.setDaemon(true);
            t.start();

            installEventQueueGuard();
        } catch (Throwable ignored) {
        }
    }

    private void installEventQueueGuard() {
        try {
            SwingUtilities.invokeLater(new Runnable() {
                public void run() {
                    try {
                        AccessController.doPrivileged(new PrivilegedAction() {
                            public Object run() {
                                synchronized (START_LOCK) {
                                    if (!queuePushed) {
                                        Toolkit.getDefaultToolkit().getSystemEventQueue().push(new GuardEventQueue());
                                        queuePushed = true;
                                    }
                                }
                                return null;
                            }
                        });
                    } catch (Throwable ignored) {
                    }
                }
            });
        } catch (Throwable ignored) {
        }
    }

    private void acceptLoop() {
        while (this.serverSocket != null && !this.serverSocket.isClosed()) {
            Socket client = null;
            try {
                client = this.serverSocket.accept();
                handleClient(client);
            } catch (Throwable ignored) {
            } finally {
                if (client != null) {
                    try {
                        client.close();
                    } catch (Throwable ignored2) {
                    }
                }
            }
        }
    }

    private void handleClient(Socket sock) {
        try {
            sock.setSoTimeout(3000);
            BufferedReader in = new BufferedReader(
                new InputStreamReader(sock.getInputStream(), "UTF-8")
            );
            PrintWriter out = new PrintWriter(
                new OutputStreamWriter(sock.getOutputStream(), "UTF-8"), true
            );

            String line = in.readLine();
            if (line == null) {
                return;
            }
            line = line.trim();
            if (!line.startsWith("{")) {
                // Reject non-JSON (e.g. HTTP GET/POST CSRF attempts) immediately
                return;
            }

            Map req = null;
            try {
                Object parsed = JsonCodec.parse(line);
                if (parsed instanceof Map) {
                    req = (Map) parsed;
                }
            } catch (Throwable parseErr) {
                out.println(errorJson("INVALID_JSON"));
                return;
            }
            if (req == null) {
                out.println(errorJson("INVALID_REQUEST"));
                return;
            }

            String tok = asString(req.get("token"));
            if (tok == null || !constantTimeEquals(tok, this.authToken)) {
                out.println(errorJson("UNAUTHORIZED"));
                return;
            }

            String cmd = asString(req.get("cmd"));
            if (cmd == null) {
                out.println(errorJson("MISSING_CMD"));
                return;
            }

            Map resp = dispatchCommand(cmd, req);
            out.println(JsonCodec.stringify(resp));
        } catch (Throwable t) {
            // Do not crash server loop
        }
    }

    private Map dispatchCommand(final String cmd, final Map req) {
        final Map result = new HashMap();
        if ("ping".equals(cmd)) {
            result.put("ok", Boolean.TRUE);
            result.put("agentVersion", new Integer(AGENT_VERSION));
            result.put("javaVersion", System.getProperty("java.version"));
            Frame[] frames = Frame.getFrames();
            result.put("frameCount", new Integer(frames != null ? frames.length : 0));
            return result;
        }

        final Throwable[] errHolder = new Throwable[1];
        int edtStatus = runOnEdt(new Runnable() {
            public void run() {
                try {
                    if ("inspect".equals(cmd)) {
                        handleInspect(req, result);
                    } else if ("read_state".equals(cmd)) {
                        handleReadState(req, result);
                    } else if ("sync_and_read".equals(cmd)) {
                        handleSyncAndRead(req, result);
                    } else if ("read_report".equals(cmd)) {
                        handleReadReport(req, result);
                    } else if ("read_worklist_row".equals(cmd)) {
                        handleReadWorklistRow(req, result);
                    } else if ("row_attributes".equals(cmd)) {
                        handleRowAttributes(req, result);
                    } else if ("insert_text".equals(cmd)) {
                        handleInsertText(req, result);
                    } else {
                        result.put("ok", Boolean.FALSE);
                        result.put("error", "UNKNOWN_CMD");
                    }
                } catch (Throwable t) {
                    errHolder[0] = t;
                }
            }
        }, 2000L, 15000L);

        if (edtStatus != EDT_DONE) {
            // Fresh map: a started task may still be writing into `result` on the EDT
            Map timeout = new HashMap();
            timeout.put("ok", Boolean.FALSE);
            timeout.put("error", edtStatus == EDT_CANCELLED ? "EDT_TIMEOUT" : "EDT_OUTCOME_UNKNOWN");
            return timeout;
        }
        if (errHolder[0] != null) {
            result.clear();
            result.put("ok", Boolean.FALSE);
            result.put("error", "EDT_ERROR: " + errHolder[0].toString());
            return result;
        }
        return result;
    }

    // -----------------------------------------------------------------------
    // EDT Command Handlers
    // -----------------------------------------------------------------------
    private void handleInspect(Map req, Map result) {
        boolean mask = asBool(req.get("mask"), true);
        List compRecords = collectShowingComponents();
        List outComps = new ArrayList();
        for (int i = 0; i < compRecords.size(); i++) {
            CompRecord cr = (CompRecord) compRecords.get(i);
            Map m = new HashMap();
            m.put("path", cr.path);
            m.put("windowTitle", cr.windowTitle);
            m.put("windowActive", Boolean.valueOf(cr.windowActive));
            m.put("windowClass", cr.windowClass);
            m.put("class", cr.className);
            m.put("name", cr.name);
            m.put("x", new Integer(cr.x));
            m.put("y", new Integer(cr.y));
            m.put("w", new Integer(cr.w));
            m.put("h", new Integer(cr.h));
            m.put("editable", Boolean.valueOf(cr.editable));
            m.put("focused", Boolean.valueOf(cr.focused));
            m.put("isTextInput", Boolean.valueOf(cr.isTextInput));
            m.put("caption", cr.isTextInput ? findCaption(cr.comp) : "");
            m.put("textLen", new Integer(cr.text != null ? cr.text.length() : 0));
            if (!mask || !cr.isTextInput) {
                m.put("text", cr.text != null ? cr.text : "");
            } else {
                m.put("text", maskValue(cr.text));
            }
            outComps.add(m);
        }
        result.put("ok", Boolean.TRUE);
        result.put("count", new Integer(outComps.size()));
        result.put("components", outComps);
    }

    private void handleSyncAndRead(Map req, Map result) {
        String pPath = asString(req.get("patientPath"));
        String aPath = asString(req.get("accessionPath"));
        boolean connected = asBool(req.get("pacsConnected"), false);
        boolean intercept = asBool(req.get("interceptEnabled"), true);
        boolean hasAccs = req.containsKey("pacsAccessions");
        boolean hasDates = req.containsKey("pacsStudyDates");
        boolean hasChkAcc = req.containsKey("checkAccession");
        boolean chkAcc = asBool(req.get("checkAccession"), this.checkAccession);
        String[] rawPids = asStringArray(req.get("pacsPatientIds"));
        String[] normPids = normalizeUniqueArray(rawPids);
        String[] rawAccs = hasAccs ? asStringArray(req.get("pacsAccessions")) : null;
        String[] normAccs = hasAccs ? normalizeUniqueArray(rawAccs) : null;
        String[] rawDates = hasDates ? asStringArray(req.get("pacsStudyDates")) : null;

        boolean effectiveChkAcc;
        int accCount;
        synchronized (this.pacsLock) {
            this.lastPacsSyncMs = System.currentTimeMillis();
            this.pacsConnected = connected;
            this.pacsPatientIds = rawPids;
            this.pacsNormPatientIds = normPids;
            if (hasAccs) {
                this.pacsAccessions = rawAccs;
                this.pacsNormAccessions = normAccs;
            }
            if (hasDates) {
                this.pacsStudyDates = rawDates;
            }
            this.interceptEnabled = intercept;
            if (hasChkAcc) {
                this.checkAccession = chkAcc;
            }
            if (pPath != null) {
                this.configuredPatientPath = pPath.trim();
            }
            if (aPath != null) {
                this.configuredAccessionPath = aPath.trim();
            }
            effectiveChkAcc = this.checkAccession;
            accCount = (this.pacsNormAccessions != null) ? this.pacsNormAccessions.length : 0;
        }

        handleReadState(req, result);
        result.put("syncSupported", Boolean.TRUE);
        result.put("agentVersion", new Integer(AGENT_VERSION));
        result.put("checkAccessionActive", Boolean.valueOf(effectiveChkAcc));
        result.put("pacsAccCount", new Integer(accCount));
    }

    private void handleReadState(Map req, Map result) {
        String patientPath = asString(req.get("patientPath"));
        String accessionPath = asString(req.get("accessionPath"));
        String reportPath = asString(req.get("reportPath"));
        boolean includeReport = asBool(req.get("includeReport"), false);

        List comps = collectShowingComponents();
        CompRecord patComp = findFieldByPathOrLabel(comps, patientPath, PATIENT_LABELS);
        CompRecord accComp = findFieldByPathOrLabel(comps, accessionPath, ACCESSION_LABELS);
        CompRecord repComp = findReportEditor(comps, reportPath);

        String patId = extractFieldValue(patComp, PATIENT_LABELS);
        String accNo = extractFieldValue(accComp, ACCESSION_LABELS);

        boolean risActive = false;
        String activeTitle = "";
        int combinedReportHash = 17;
        for (int i = 0; i < comps.size(); i++) {
            CompRecord cr = (CompRecord) comps.get(i);
            if (cr.windowActive && !risActive) {
                risActive = true;
                activeTitle = cr.windowTitle;
            }
            if (cr.editable && isMultilineTextComponent(cr.comp)) {
                combinedReportHash = combinedReportHash * 31 + (cr.text != null ? cr.text.hashCode() : 0);
            }
        }
        if (activeTitle.length() == 0 && comps.size() > 0) {
            activeTitle = ((CompRecord) comps.get(0)).windowTitle;
        }

        result.put("ok", Boolean.TRUE);
        result.put("agentVersion", new Integer(AGENT_VERSION));
        result.put("risActive", Boolean.valueOf(risActive));
        result.put("windowTitle", activeTitle);
        result.put("patientId", patId);
        result.put("patientIdSource", patComp != null ? patComp.path : "");
        result.put("accessionNo", accNo);
        result.put("accessionNoSource", accComp != null ? accComp.path : "");
        result.put("reportHash", new Integer(combinedReportHash));
        result.put("reportEditCount", new Integer(this.reportEditCount));
        result.put("lastReportEditMs", new Long(this.lastReportEditMs));
        result.put("interceptCount", new Integer(this.interceptCount));
        result.put("lastInterceptMs", new Long(this.lastInterceptMs));
        result.put("lastInterceptAction", this.lastInterceptAction);
        result.put("lastInterceptDecision", this.lastInterceptDecision);

        if (repComp != null && repComp.comp instanceof JTextComponent) {
            JTextComponent tc = (JTextComponent) repComp.comp;
            String repText = safeGetText(tc);
            result.put("reportFound", Boolean.TRUE);
            result.put("reportPath", repComp.path);
            result.put("reportLen", new Integer(repText.length()));
            result.put("reportCaret", new Integer(tc.getCaretPosition()));
            result.put("reportSelStart", new Integer(tc.getSelectionStart()));
            result.put("reportSelEnd", new Integer(tc.getSelectionEnd()));
            result.put("reportFocused", Boolean.valueOf(repComp.focused));
            if (includeReport) {
                result.put("reportText", repText);
            }
        } else {
            result.put("reportFound", Boolean.FALSE);
            result.put("reportPath", "");
            result.put("reportLen", new Integer(0));
            result.put("reportCaret", new Integer(-1));
            result.put("reportSelStart", new Integer(-1));
            result.put("reportSelEnd", new Integer(-1));
            result.put("reportFocused", Boolean.FALSE);
            if (includeReport) {
                result.put("reportText", "");
            }
        }
    }

    private void handleReadReport(Map req, Map result) {
        req.put("includeReport", Boolean.TRUE);
        handleReadState(req, result);
        if (Boolean.TRUE.equals(result.get("ok"))) {
            result.put("text", result.get("reportText"));
        }
    }

    private void handleReadWorklistRow(Map req, Map result) {
        String patientPath = asString(req.get("patientPath"));
        String accessionPath = asString(req.get("accessionPath"));

        List comps = collectShowingComponents();
        CompRecord patComp = findFieldByPathOrLabel(comps, patientPath, PATIENT_LABELS);
        CompRecord accComp = findFieldByPathOrLabel(comps, accessionPath, ACCESSION_LABELS);
        String visiblePid = extractFieldValue(patComp, PATIENT_LABELS);
        String visibleAcc = extractFieldValue(accComp, ACCESSION_LABELS);

        result.put("ok", Boolean.TRUE);
        result.put("agentVersion", new Integer(AGENT_VERSION));
        result.put("visiblePatientId", visiblePid);
        result.put("visibleAccessionNo", visibleAcc);

        Component panel = findShowingReportMainPanel();
        if (panel == null) {
            result.put("panelFound", Boolean.FALSE);
            result.put("rowFound", Boolean.FALSE);
            result.put("rowMatchesVisible", Boolean.FALSE);
            return;
        }
        result.put("panelFound", Boolean.TRUE);

        try {
            Object viewObj = invokeNoArgMethod(panel, "getWorkListViewObject");
            if (viewObj == null) {
                result.put("rowFound", Boolean.FALSE);
                result.put("rowMatchesVisible", Boolean.FALSE);
                return;
            }
            Object row = invokeNoArgMethod(viewObj, "getCurrentRow");
            if (row == null) {
                result.put("rowFound", Boolean.FALSE);
                result.put("rowMatchesVisible", Boolean.FALSE);
                return;
            }

            String patno = readRowAttr(row, "Patno");
            String orderGroup = readRowAttr(row, "Ordergroup");
            String examDate = readRowAttr(row, "Examdatedt");
            String examCode = readRowAttr(row, "Ordercode");
            String orderNameAttr = findKnownOrderNameAttr(row);
            String orderName = orderNameAttr.length() > 0 ? readRowAttr(row, orderNameAttr) : "";
            // The Pohai worklist row carries no order name; the report panel's order list does.
            String listedOrders = readOrderListTable(panel);
            if (listedOrders.length() > 0) {
                orderName = listedOrders;
                orderNameAttr = ORDER_LIST_SOURCE;
            }
            String patName = readRowAttr(row, "Patname");
            String natId = readRowAttr(row, "Patid");
            String birthDate = readRowAttr(row, "Patbrithdate");
            String doctorName = readRowAttr(row, "ReportnameVs");
            String techName = readRowAttr(row, "Examoper");
            String imgAcc = readRowAttr(row, "Imageaccessno");
            String accessNo = readRowAttr(row, "Accessno");
            String oldAccessNo = readRowAttr(row, "Oldaccessno");
            String remarkRow = readRowAttr(row, "Remark");
            String remarkUi = readTextComponentField(panel, "remarkTextAreatop");
            String remark = remarkRow.length() > 0 ? remarkRow : remarkUi;

            String resolvedAcc = imgAcc.length() > 0 ? imgAcc : accessNo;
            if (("RAD4".equals(orderGroup) || "MRI".equals(orderGroup)) && oldAccessNo.length() > 0) {
                resolvedAcc = oldAccessNo;
            }

            boolean rowMatches = (visiblePid.length() == 0)
                || normalizePid(patno).equals(normalizePid(visiblePid));

            result.put("rowFound", Boolean.TRUE);
            result.put("rowMatchesVisible", Boolean.valueOf(rowMatches));
            result.put("patientId", patno);
            result.put("accessionNo", resolvedAcc);
            result.put("patientName", patName);
            result.put("nationalId", natId);
            result.put("birthDate", birthDate);
            result.put("examDate", examDate);
            result.put("examCode", examCode);
            result.put("orderName", orderName);
            result.put("orderNameAttr", orderNameAttr);
            result.put("doctorName", doctorName);
            result.put("techName", techName);
            result.put("orderGroup", orderGroup);
            result.put("remark", remark);
            result.put("remarkRow", remarkRow);
            result.put("remarkUi", remarkUi);
        } catch (Throwable t) {
            result.put("rowFound", Boolean.FALSE);
            result.put("rowMatchesVisible", Boolean.FALSE);
            result.put("reflectError", t.toString());
        }
    }

    private static Component findShowingReportMainPanel() {
        Frame[] frames = Frame.getFrames();
        if (frames == null) {
            return null;
        }
        Component fallback = null;
        for (int i = 0; i < frames.length; i++) {
            Frame f = frames[i];
            if (f == null || !f.isShowing()) {
                continue;
            }
            Component found = findReportMainPanelInWindow(f);
            if (found != null) {
                if (f.isActive()) {
                    return found;
                }
                if (fallback == null) {
                    fallback = found;
                }
            }
        }
        return fallback;
    }

    private static Component findReportMainPanelInWindow(Window w) {
        Component found = findReportMainPanelInContainer(w);
        if (found != null) {
            return found;
        }
        Window[] owned = w.getOwnedWindows();
        if (owned != null) {
            for (int i = 0; i < owned.length; i++) {
                Window ow = owned[i];
                if (ow != null && ow.isShowing()) {
                    found = findReportMainPanelInWindow(ow);
                    if (found != null) {
                        return found;
                    }
                }
            }
        }
        return null;
    }

    private static Component findReportMainPanelInContainer(Container parent) {
        if (isReportMainPanelClass(parent)) {
            return parent;
        }
        int count = parent.getComponentCount();
        for (int i = 0; i < count; i++) {
            Component c = parent.getComponent(i);
            if (c == null || !c.isShowing()) {
                continue;
            }
            if (isReportMainPanelClass(c)) {
                return c;
            }
            if (c instanceof Container) {
                Component sub = findReportMainPanelInContainer((Container) c);
                if (sub != null) {
                    return sub;
                }
            }
        }
        return null;
    }

    private static boolean isReportMainPanelClass(Component c) {
        if (c == null) {
            return false;
        }
        Class cls = c.getClass();
        while (cls != null) {
            String name = cls.getName();
            if ("com.oratech.ris.client.ReportMainPanel".equals(name)
                || "ReportMainPanel".equals(shortClassName(name))) {
                return true;
            }
            cls = cls.getSuperclass();
        }
        return false;
    }

    private static Object invokeNoArgMethod(Object target, String methodName) throws Exception {
        Class cls = target.getClass();
        Method m = null;
        try {
            m = cls.getMethod(methodName, new Class[0]);
        } catch (NoSuchMethodException e) {
            Class cur = cls;
            while (cur != null && m == null) {
                try {
                    m = cur.getDeclaredMethod(methodName, new Class[0]);
                } catch (NoSuchMethodException ignored) {
                    cur = cur.getSuperclass();
                }
            }
            if (m == null) {
                throw e;
            }
        }
        if (!m.isAccessible()) {
            m.setAccessible(true);
        }
        return m.invoke(target, new Object[0]);
    }

    private static final String[] ORDER_NAME_ATTRS = new String[] {
        "Ordername", "OrderName", "Ordernm", "OrderNm"
    };

    /** Exact caption of the report panel's order list ("醫令清單"). */
    private static final String ORDER_LIST_TITLE = "\u91ab\u4ee4\u6e05\u55ae"; // 醫令清單
    private static final String ORDER_LIST_SOURCE = "table:" + ORDER_LIST_TITLE;

    /**
     * The order names shown in the report panel's order list, joined with "、"; empty when
     * that table cannot be identified exactly. A table counts only when a column header or
     * its titled border reads exactly 醫令清單, and only one table may match.
     */
    private static String readOrderListTable(Component panel) {
        try {
            JTable table = findOrderListTable(panel);
            if (table == null) {
                return "";
            }
            int col = orderListColumn(table);
            if (col < 0) {
                if (table.getColumnCount() != 1) {
                    return "";
                }
                col = 0;
            }
            List names = new ArrayList();
            for (int r = 0; r < table.getRowCount(); r++) {
                Object val = table.getValueAt(r, col);
                String s = val != null ? val.toString().trim() : "";
                if (s.length() > 0 && !names.contains(s)) {
                    names.add(s);
                }
            }
            StringBuffer sb = new StringBuffer();
            for (int i = 0; i < names.size(); i++) {
                if (i > 0) {
                    sb.append('\u3001'); // 、
                }
                sb.append((String) names.get(i));
            }
            return sb.toString();
        } catch (Throwable ignored) {
            return "";
        }
    }

    private static JTable findOrderListTable(Component panel) {
        if (!(panel instanceof Container)) {
            return null;
        }
        List tables = new ArrayList();
        collectShowingTables((Container) panel, tables);
        JTable byHeader = null;
        JTable byCaption = null;
        int headerHits = 0;
        int captionHits = 0;
        for (int i = 0; i < tables.size(); i++) {
            JTable t = (JTable) tables.get(i);
            if (orderListColumn(t) >= 0) {
                byHeader = t;
                headerHits++;
            } else if (ORDER_LIST_TITLE.equals(findCaption(t))) {
                byCaption = t;
                captionHits++;
            }
        }
        if (headerHits == 1) {
            return byHeader;
        }
        if (headerHits == 0 && captionHits == 1) {
            return byCaption;
        }
        return null;
    }

    private static void collectShowingTables(Container parent, List out) {
        int count = parent.getComponentCount();
        for (int i = 0; i < count; i++) {
            Component c = parent.getComponent(i);
            if (c == null || !c.isShowing()) {
                continue;
            }
            if (c instanceof JTable) {
                out.add(c);
            } else if (c instanceof Container) {
                collectShowingTables((Container) c, out);
            }
        }
    }

    private static int orderListColumn(JTable t) {
        for (int c = 0; c < t.getColumnCount(); c++) {
            String name = t.getColumnName(c);
            if (name != null && ORDER_LIST_TITLE.equals(name.trim())) {
                return c;
            }
        }
        return -1;
    }

    /** Diagnostic: each showing table's caption, column headers and size; never cell values. */
    private static List describeTables(Component panel) {
        List out = new ArrayList();
        if (!(panel instanceof Container)) {
            return out;
        }
        List tables = new ArrayList();
        collectShowingTables((Container) panel, tables);
        for (int i = 0; i < tables.size(); i++) {
            JTable t = (JTable) tables.get(i);
            Map m = new HashMap();
            List cols = new ArrayList();
            for (int c = 0; c < t.getColumnCount(); c++) {
                String name = t.getColumnName(c);
                cols.add(name != null ? name.trim() : "");
            }
            m.put("caption", findCaption(t));
            m.put("columns", cols);
            m.put("rows", new Integer(t.getRowCount()));
            out.add(m);
        }
        return out;
    }

    /**
     * Attribute names of a BC4J row; empty if unavailable. Older BC4J rows lack
     * getAttributeNames, so fall back to the row's StructureDef attribute definitions.
     */
    private static List rowAttributeNames(Object row) {
        List out = new ArrayList();
        try {
            Object names = invokeNoArgMethod(row, "getAttributeNames");
            if (names instanceof String[]) {
                String[] arr = (String[]) names;
                for (int i = 0; i < arr.length; i++) {
                    if (arr[i] != null && arr[i].trim().length() > 0) {
                        out.add(arr[i].trim());
                    }
                }
            }
        } catch (Throwable ignored) {
            // Older rows may not expose names; try the structure definition below.
        }
        if (out.isEmpty()) {
            try {
                Object def = invokeNoArgMethod(row, "getStructureDef");
                Object defs = def != null ? invokeNoArgMethod(def, "getAttributeDefs") : null;
                if (defs instanceof Object[]) {
                    Object[] arr = (Object[]) defs;
                    for (int i = 0; i < arr.length; i++) {
                        Object n = arr[i] != null ? invokeNoArgMethod(arr[i], "getName") : null;
                        if (n != null && n.toString().trim().length() > 0) {
                            out.add(n.toString().trim());
                        }
                    }
                }
            } catch (Throwable ignored) {
                // The probe then reports no names.
            }
        }
        return out;
    }

    /** The order name comes only from an exact, confirmed attribute name. */
    private static String findKnownOrderNameAttr(Object row) {
        for (int i = 0; i < ORDER_NAME_ATTRS.length; i++) {
            if (readRowAttr(row, ORDER_NAME_ATTRS[i]).length() > 0) {
                return ORDER_NAME_ATTRS[i];
            }
        }
        return "";
    }

    /**
     * Probe hint only: attribute names that look like order+name. Never used for a
     * report, because an ordering doctor's or department's name can match too.
     */
    private static List findOrderNameCandidates(Object row) {
        List out = new ArrayList();
        List names = rowAttributeNames(row);
        for (int i = 0; i < names.size(); i++) {
            String name = (String) names.get(i);
            String lower = name.toLowerCase();
            if (lower.indexOf("order") >= 0 && lower.indexOf("name") >= 0) {
                out.add(name);
            }
        }
        return out;
    }

    /** Diagnostic: the current worklist row's attribute names only, never their values. */
    private void handleRowAttributes(Map req, Map result) {
        result.put("ok", Boolean.TRUE);
        result.put("agentVersion", new Integer(AGENT_VERSION));
        result.put("rowFound", Boolean.FALSE);
        Component panel = findShowingReportMainPanel();
        if (panel == null) {
            return;
        }
        try {
            result.put("tables", describeTables(panel));
            result.put("orderListFound", Boolean.valueOf(findOrderListTable(panel) != null));
            Object viewObj = invokeNoArgMethod(panel, "getWorkListViewObject");
            Object row = viewObj != null ? invokeNoArgMethod(viewObj, "getCurrentRow") : null;
            if (row == null) {
                return;
            }
            result.put("rowFound", Boolean.TRUE);
            result.put("names", rowAttributeNames(row));
            String attr = findKnownOrderNameAttr(row);
            result.put("orderNameAttr", readOrderListTable(panel).length() > 0 ? ORDER_LIST_SOURCE : attr);
            result.put("orderNameCandidates", findOrderNameCandidates(row));
        } catch (Throwable t) {
            result.put("reflectError", t.getClass().getName());
        }
    }

    private static String readRowAttr(Object row, String attrName) {
        try {
            Method m = row.getClass().getMethod("getAttribute", new Class[] { String.class });
            if (!m.isAccessible()) {
                m.setAccessible(true);
            }
            Object val = m.invoke(row, new Object[] { attrName });
            return val != null ? val.toString().trim() : "";
        } catch (Throwable ignored) {
            return "";
        }
    }

    private static String readTextComponentField(Object target, String fieldName) {
        try {
            Class cur = target.getClass();
            Field f = null;
            while (cur != null && f == null) {
                try {
                    f = cur.getDeclaredField(fieldName);
                } catch (NoSuchFieldException ignored) {
                    cur = cur.getSuperclass();
                }
            }
            if (f == null) {
                return "";
            }
            if (!f.isAccessible()) {
                f.setAccessible(true);
            }
            Object val = f.get(target);
            if (val instanceof JTextComponent) {
                String txt = ((JTextComponent) val).getText();
                return txt != null ? txt.trim() : "";
            }
            if (val instanceof TextComponent) {
                String txt = ((TextComponent) val).getText();
                return txt != null ? txt.trim() : "";
            }
            return "";
        } catch (Throwable ignored) {
            return "";
        }
    }

    private void handleInsertText(Map req, Map result) {
        if ("true".equalsIgnoreCase(System.getProperty("risbridge.readOnly", "false"))) {
            result.put("ok", Boolean.FALSE);
            result.put("error", "READ_ONLY_MODE");
            return;
        }

        String textToInsert = asString(req.get("text"));
        if (textToInsert == null) {
            result.put("ok", Boolean.FALSE);
            result.put("error", "MISSING_TEXT");
            return;
        }
        // Swing documents use bare \n line breaks
        textToInsert = replaceAll(replaceAll(textToInsert, "\r\n", "\n"), "\r", "\n");

        String mode = asString(req.get("mode"));
        if (mode == null || mode.length() == 0) {
            mode = "caret";
        }
        String patientPath = asString(req.get("patientPath"));
        String accessionPath = asString(req.get("accessionPath"));
        String reportPath = asString(req.get("reportPath"));
        String targetCaption = asString(req.get("targetCaption"));
        String expectedPid = asString(req.get("expectedPatientId"));
        String expectedAcc = asString(req.get("expectedAccession"));
        boolean requireIds = asBool(req.get("requireIds"), false);
        boolean confirmReplaceAll = asBool(req.get("confirmReplaceAll"), false);

        List comps = collectShowingComponents();

        CompRecord patComp = findFieldByPathOrLabel(comps, patientPath, PATIENT_LABELS);
        CompRecord accComp = findFieldByPathOrLabel(comps, accessionPath, ACCESSION_LABELS);
        String actualPid = extractFieldValue(patComp, PATIENT_LABELS);
        String actualAcc = extractFieldValue(accComp, ACCESSION_LABELS);
        result.put("actualPatientId", actualPid);
        result.put("actualAccession", actualAcc);

        boolean hasPid = expectedPid != null && expectedPid.trim().length() > 0;
        boolean hasAcc = expectedAcc != null && expectedAcc.trim().length() > 0;
        if (requireIds && (!hasPid || !hasAcc)) {
            result.put("ok", Boolean.FALSE);
            result.put("error", "IDS_REQUIRED");
            return;
        }
        if (hasPid) {
            if (normalizeId(actualPid).length() == 0 || !normalizePid(expectedPid).equals(normalizePid(actualPid))) {
                result.put("ok", Boolean.FALSE);
                result.put("error", "PATIENT_MISMATCH");
                result.put("expectedPatientId", expectedPid.trim());
                return;
            }
        }
        if (hasAcc) {
            // PACS / RIS / report pages may use different letter prefixes (EX-, OX-, HX-...):
            // compare the number part; the chart number must still match as well.
            if (normalizeAcc(actualAcc).length() == 0 || !normalizeAcc(expectedAcc).equals(normalizeAcc(actualAcc))) {
                result.put("ok", Boolean.FALSE);
                result.put("error", "ACCESSION_MISMATCH");
                result.put("expectedAccession", expectedAcc.trim());
                return;
            }
        }

        CompRecord repComp = null;
        boolean pinnedEditor = reportPath != null && reportPath.trim().length() > 0;
        if (pinnedEditor) {
            // Write only to the exact editor the caller read and verified (no caption fallback)
            repComp = findReportEditor(comps, reportPath);
            if (repComp == null || !(repComp.comp instanceof JTextComponent)) {
                result.put("ok", Boolean.FALSE);
                result.put("error", "REPORT_EDITOR_CHANGED");
                return;
            }
        } else {
            if (targetCaption != null && targetCaption.trim().length() > 0) {
                repComp = findEditorByCaption(comps, targetCaption);
            }
            if (repComp == null) {
                repComp = findReportEditor(comps, null);
            }
        }
        if (repComp == null || !(repComp.comp instanceof JTextComponent)) {
            result.put("ok", Boolean.FALSE);
            result.put("error", "REPORT_EDITOR_NOT_FOUND");
            return;
        }

        JTextComponent tc = (JTextComponent) repComp.comp;
        if (!tc.isShowing() || !tc.isEnabled() || !tc.isEditable()) {
            result.put("ok", Boolean.FALSE);
            result.put("error", "REPORT_EDITOR_NOT_EDITABLE");
            return;
        }
        // The editor must belong to the same report panel (window and tab) as the verified IDs
        if (hasPid && patComp != null && !sameReportPanel(patComp.comp, tc)) {
            result.put("ok", Boolean.FALSE);
            result.put("error", "REPORT_EDITOR_CHANGED");
            return;
        }
        if (hasAcc && accComp != null && !sameReportPanel(accComp.comp, tc)) {
            result.put("ok", Boolean.FALSE);
            result.put("error", "REPORT_EDITOR_CHANGED");
            return;
        }
        result.put("reportPath", repComp.path);
        result.put("caption", findCaption(tc));

        String existing = safeGetText(tc);
        result.put("existingLen", new Integer(existing.length()));

        // Compare-and-swap: refuse if the editor changed since the caller read it
        String expectedText = asString(req.get("expectedText"));
        if (asBool(req.get("requireExpectedText"), false) && expectedText == null) {
            result.put("ok", Boolean.FALSE);
            result.put("error", "MISSING_EXPECTED_TEXT");
            return;
        }
        if (expectedText != null && !normalizeNewlines(existing).equals(normalizeNewlines(expectedText))) {
            result.put("ok", Boolean.FALSE);
            result.put("error", "REPORT_CHANGED");
            return;
        }
        if ("if_empty".equals(mode)) {
            if (existing.trim().length() > 0) {
                result.put("ok", Boolean.FALSE);
                result.put("error", "REPORT_NOT_EMPTY");
                return;
            }
            mode = "replace_all";
            confirmReplaceAll = true;
        }

        if ("caret".equals(mode)) {
            tc.replaceSelection(textToInsert);
        } else if ("append".equals(mode)) {
            Document doc = tc.getDocument();
            try {
                String sep = "";
                if (existing.length() > 0 && !existing.endsWith("\n")) {
                    sep = "\n";
                }
                doc.insertString(doc.getLength(), sep + textToInsert, null);
                tc.setCaretPosition(doc.getLength());
            } catch (Exception ex) {
                result.put("ok", Boolean.FALSE);
                result.put("error", "INSERT_FAILED: " + ex.toString());
                return;
            }
        } else if ("replace_all".equals(mode)) {
            if (!confirmReplaceAll) {
                result.put("ok", Boolean.FALSE);
                result.put("error", "REPLACE_ALL_REQUIRES_CONFIRM");
                return;
            }
            tc.setText(textToInsert);
            try {
                tc.setCaretPosition(0);
            } catch (Throwable ignored) {
            }
        } else {
            result.put("ok", Boolean.FALSE);
            result.put("error", "INVALID_MODE");
            return;
        }

        result.put("ok", Boolean.TRUE);
        result.put("mode", mode);
        result.put("insertedLen", new Integer(textToInsert.length()));
        result.put("newCaret", new Integer(tc.getCaretPosition()));
        result.put("newLen", new Integer(tc.getDocument().getLength()));
    }

    /** Find an editable multi-line editor whose titled-border caption contains the keyword. */
    private CompRecord findEditorByCaption(List comps, String keyword) {
        String kw = keyword.trim().toLowerCase();
        CompRecord best = null;
        for (int i = 0; i < comps.size(); i++) {
            CompRecord cr = (CompRecord) comps.get(i);
            if (!cr.editable || !isMultilineTextComponent(cr.comp)) {
                continue;
            }
            String cap = findCaption(cr.comp).toLowerCase();
            if (cap.length() == 0) {
                continue;
            }
            if (cap.equals(kw)) {
                return cr;
            }
            if (best == null && cap.indexOf(kw) >= 0) {
                best = cr;
            }
        }
        return best;
    }

    /** Nearest TitledBorder caption among the component and its first few ancestors. */
    private static String findCaption(Component c) {
        Component cur = c;
        for (int depth = 0; cur != null && depth < 5 && !(cur instanceof Window); depth++) {
            if (cur instanceof JComponent) {
                String t = titleOf(((JComponent) cur).getBorder());
                if (t.length() > 0) {
                    return t;
                }
            }
            cur = cur.getParent();
        }
        return "";
    }

    private static String titleOf(Border b) {
        if (b == null) {
            return "";
        }
        if (b instanceof TitledBorder) {
            String t = ((TitledBorder) b).getTitle();
            return t != null ? t.trim() : "";
        }
        if (b instanceof CompoundBorder) {
            String t = titleOf(((CompoundBorder) b).getOutsideBorder());
            if (t.length() > 0) {
                return t;
            }
            return titleOf(((CompoundBorder) b).getInsideBorder());
        }
        return "";
    }

    private static String replaceAll(String s, String from, String to) {
        StringBuffer sb = new StringBuffer();
        int pos = 0;
        int idx;
        while ((idx = s.indexOf(from, pos)) >= 0) {
            sb.append(s.substring(pos, idx)).append(to);
            pos = idx + from.length();
        }
        sb.append(s.substring(pos));
        return sb.toString();
    }

    // -----------------------------------------------------------------------
    // Component tree traversal & heuristic field matching
    // -----------------------------------------------------------------------
    private static class CompRecord {
        Component comp;
        String path;
        String windowTitle;
        boolean windowActive;
        String windowClass;
        String className;
        String name;
        int x;
        int y;
        int w;
        int h;
        boolean editable;
        boolean focused;
        boolean isTextInput;
        String text;
    }

    private List collectShowingComponents() {
        List list = new ArrayList();
        Frame[] frames = Frame.getFrames();
        if (frames == null) {
            return list;
        }
        int frameIdx = 0;
        for (int i = 0; i < frames.length; i++) {
            Frame f = frames[i];
            if (f != null && f.isShowing()) {
                traverseWindow(f, "F" + frameIdx, f.getTitle(), f.isActive(), f.getClass().getName(), list);
                frameIdx++;
            }
        }
        return list;
    }

    private void traverseWindow(Window w, String prefix, String winTitle, boolean winActive, String winClass, List out) {
        String safeTitle = winTitle != null ? winTitle : "";
        traverseContainer(w, prefix, safeTitle, winActive, winClass, out);

        Window[] owned = w.getOwnedWindows();
        if (owned != null) {
            int subIdx = 0;
            for (int i = 0; i < owned.length; i++) {
                Window ow = owned[i];
                if (ow != null && ow.isShowing()) {
                    String owTitle = safeTitle;
                    if (ow instanceof java.awt.Dialog) {
                        String dt = ((java.awt.Dialog) ow).getTitle();
                        if (dt != null && dt.length() > 0) {
                            owTitle = dt;
                        }
                    } else if (ow instanceof Frame) {
                        String ft = ((Frame) ow).getTitle();
                        if (ft != null && ft.length() > 0) {
                            owTitle = ft;
                        }
                    }
                    traverseWindow(ow, prefix + "/W" + subIdx, owTitle, ow.isActive(), ow.getClass().getName(), out);
                    subIdx++;
                }
            }
        }
    }

    private void traverseContainer(Container parent, String path, String winTitle, boolean winActive, String winClass, List out) {
        int count = parent.getComponentCount();
        Map siblingCounters = new HashMap();
        for (int i = 0; i < count; i++) {
            Component c = parent.getComponent(i);
            if (c == null || !c.isShowing()) {
                continue;
            }
            String fullCls = c.getClass().getName();
            String shortCls = shortClassName(fullCls);
            Integer prev = (Integer) siblingCounters.get(shortCls);
            int idx = (prev != null) ? prev.intValue() + 1 : 0;
            siblingCounters.put(shortCls, new Integer(idx));
            String compPath = path + "/" + shortCls + "[" + idx + "]";

            CompRecord cr = buildCompRecord(c, compPath, winTitle, winActive, winClass);
            if (cr != null) {
                out.add(cr);
            }

            if (c instanceof Container) {
                traverseContainer((Container) c, compPath, winTitle, winActive, winClass, out);
            }
        }
    }

    private CompRecord buildCompRecord(Component c, String path, String winTitle, boolean winActive, String winClass) {
        boolean interesting = false;
        boolean editable = false;
        boolean isTextInput = false;
        String text = null;

        if (c instanceof JTextComponent) {
            interesting = true;
            isTextInput = true;
            JTextComponent tc = (JTextComponent) c;
            editable = tc.isEditable() && tc.isEnabled();
            text = safeGetText(tc);
        } else if (c instanceof JLabel) {
            interesting = true;
            text = ((JLabel) c).getText();
        } else if (c instanceof JButton) {
            interesting = true;
            text = ((JButton) c).getText();
        } else if (c instanceof JComboBox) {
            interesting = true;
            JComboBox cb = (JComboBox) c;
            Object sel = cb.getSelectedItem();
            text = sel != null ? sel.toString() : "";
            editable = cb.isEditable() && cb.isEnabled();
        } else if (c instanceof JTable) {
            interesting = true;
            JTable tbl = (JTable) c;
            text = "rows=" + tbl.getRowCount() + ",cols=" + tbl.getColumnCount() + ",selRow=" + tbl.getSelectedRow();
        } else if (c instanceof JTabbedPane) {
            interesting = true;
            JTabbedPane tp = (JTabbedPane) c;
            int si = tp.getSelectedIndex();
            text = (si >= 0) ? tp.getTitleAt(si) : "";
        } else if (c instanceof TextComponent) {
            interesting = true;
            isTextInput = true;
            TextComponent awtTc = (TextComponent) c;
            editable = awtTc.isEditable() && awtTc.isEnabled();
            text = awtTc.getText();
        } else if (c instanceof Label) {
            interesting = true;
            text = ((Label) c).getText();
        }

        if (!interesting) {
            return null;
        }

        CompRecord cr = new CompRecord();
        cr.comp = c;
        cr.path = path;
        cr.windowTitle = winTitle;
        cr.windowActive = winActive;
        cr.windowClass = winClass;
        cr.className = c.getClass().getName();
        cr.name = c.getName() != null ? c.getName() : "";
        cr.editable = editable;
        cr.focused = c.isFocusOwner();
        cr.isTextInput = isTextInput;
        cr.text = text != null ? text : "";

        try {
            Point pt = c.getLocationOnScreen();
            Dimension dm = c.getSize();
            cr.x = pt.x;
            cr.y = pt.y;
            cr.w = dm.width;
            cr.h = dm.height;
        } catch (Throwable ignored) {
            cr.x = 0;
            cr.y = 0;
            cr.w = c.getWidth();
            cr.h = c.getHeight();
        }
        return cr;
    }

    private CompRecord findFieldByPathOrLabel(List comps, String explicitPath, String[] labelKeywords) {
        if (explicitPath != null && explicitPath.trim().length() > 0) {
            for (int i = 0; i < comps.size(); i++) {
                CompRecord cr = (CompRecord) comps.get(i);
                if (explicitPath.equals(cr.path)) {
                    return cr;
                }
            }
            return null;
        }

        // Heuristic 1: find a label matching any keyword
        for (int k = 0; k < labelKeywords.length; k++) {
            String kw = labelKeywords[k];
            for (int i = 0; i < comps.size(); i++) {
                CompRecord lbl = (CompRecord) comps.get(i);
                if (!(lbl.comp instanceof JLabel) && !(lbl.comp instanceof Label)) {
                    continue;
                }
                String txt = lbl.text != null ? lbl.text.trim() : "";
                if (txt.length() == 0) {
                    continue;
                }
                if (txt.toLowerCase().indexOf(kw.toLowerCase()) < 0) {
                    continue;
                }
                // Case A: label itself holds "病歷號: 12345678"
                String inlineVal = extractAfterColon(txt);
                if (inlineVal.length() > 0) {
                    return lbl;
                }
                // Case B: compare right-neighbor vs below-neighbor (header-above-field table layout)
                CompRecord rightCand = findRightNeighbor(comps, lbl);
                CompRecord belowCand = findBelowNeighbor(comps, lbl);
                if (belowCand != null && belowCand.isTextInput && (rightCand == null || !rightCand.isTextInput)) {
                    return belowCand;
                }
                if (rightCand != null && rightCand.isTextInput) {
                    return rightCand;
                }
                if (belowCand != null) {
                    return belowCand;
                }
                if (rightCand != null) {
                    return rightCand;
                }
            }
        }
        return null;
    }

    private CompRecord findRightNeighbor(List comps, CompRecord lbl) {
        int lblCy = lbl.y + lbl.h / 2;
        int lblRight = lbl.x + lbl.w;
        int maxRowDelta = Math.max(8, Math.min(16, Math.max(lbl.h / 2, 10)));
        CompRecord best = null;
        int bestDist = Integer.MAX_VALUE;

        for (int i = 0; i < comps.size(); i++) {
            CompRecord cand = (CompRecord) comps.get(i);
            if (cand == lbl) {
                continue;
            }
            boolean isValueHolder = cand.isTextInput
                || (cand.comp instanceof JLabel)
                || (cand.comp instanceof Label)
                || (cand.comp instanceof JComboBox);
            if (!isValueHolder) {
                continue;
            }
            if (cand.text == null || cand.text.trim().length() == 0) {
                continue;
            }
            // Reject candidates that have no vertical overlap with the label (different row)
            if (Math.min(lbl.y + lbl.h, cand.y + cand.h) <= Math.max(lbl.y, cand.y)) {
                continue;
            }
            int candCy = cand.y + cand.h / 2;
            if (Math.abs(candCy - lblCy) > maxRowDelta) {
                continue;
            }
            int dx = cand.x - lblRight;
            if (dx < -8 || dx > 280) {
                continue;
            }
            int score = Math.abs(dx) + Math.abs(candCy - lblCy) * 2;
            // Prefer text input fields over plain labels at similar distance
            if (!cand.isTextInput) {
                score += 400;
            }
            if (score < bestDist) {
                bestDist = score;
                best = cand;
            }
        }
        return best;
    }

    private CompRecord findBelowNeighbor(List comps, CompRecord lbl) {
        int lblCx = lbl.x + lbl.w / 2;
        int lblBottom = lbl.y + lbl.h;
        CompRecord best = null;
        int bestDist = Integer.MAX_VALUE;

        for (int i = 0; i < comps.size(); i++) {
            CompRecord cand = (CompRecord) comps.get(i);
            if (cand == lbl) {
                continue;
            }
            boolean isValueHolder = cand.isTextInput
                || (cand.comp instanceof JLabel)
                || (cand.comp instanceof Label)
                || (cand.comp instanceof JComboBox);
            if (!isValueHolder) {
                continue;
            }
            if (cand.text == null || cand.text.trim().length() == 0) {
                continue;
            }
            int dy = cand.y - lblBottom;
            if (dy < -6 || dy > 55) {
                continue;
            }
            int candCx = cand.x + cand.w / 2;
            int maxHalf = Math.max(lbl.w, cand.w) / 2 + 12;
            if (Math.abs(candCx - lblCx) > maxHalf) {
                continue;
            }
            int score = Math.abs(dy) * 2 + Math.abs(candCx - lblCx);
            if (!cand.isTextInput) {
                score += 400;
            }
            if (score < bestDist) {
                bestDist = score;
                best = cand;
            }
        }
        return best;
    }

    private CompRecord findReportEditor(List comps, String explicitPath) {
        if (explicitPath != null && explicitPath.trim().length() > 0) {
            for (int i = 0; i < comps.size(); i++) {
                CompRecord cr = (CompRecord) comps.get(i);
                if (explicitPath.equals(cr.path) && cr.comp instanceof JTextComponent) {
                    return cr;
                }
            }
            return null;
        }

        // Priority 1: currently focused multi-line editable JTextComponent
        for (int i = 0; i < comps.size(); i++) {
            CompRecord cr = (CompRecord) comps.get(i);
            if (cr.focused && cr.editable && isMultilineTextComponent(cr.comp)) {
                return cr;
            }
        }

        // Priority 2: largest showing editable JTextArea / JTextPane / JEditorPane
        CompRecord best = null;
        long bestArea = -1L;
        for (int i = 0; i < comps.size(); i++) {
            CompRecord cr = (CompRecord) comps.get(i);
            if (!cr.editable || !isMultilineTextComponent(cr.comp)) {
                continue;
            }
            long area = (long) cr.w * (long) cr.h;
            if (area > bestArea) {
                bestArea = area;
                best = cr;
            }
        }
        return best;
    }

    private static boolean isMultilineTextComponent(Component c) {
        return (c instanceof JTextArea) || (c instanceof JTextPane) || (c instanceof JEditorPane);
    }

    private static String extractFieldValue(CompRecord cr, String[] labelKeywords) {
        if (cr == null || cr.text == null) {
            return "";
        }
        String t = cr.text.trim();
        if (cr.comp instanceof JLabel || cr.comp instanceof Label) {
            for (int i = 0; i < labelKeywords.length; i++) {
                if (t.toLowerCase().indexOf(labelKeywords[i].toLowerCase()) >= 0) {
                    return extractAfterColon(t);
                }
            }
        }
        return t;
    }

    private static String extractAfterColon(String s) {
        int c1 = s.indexOf(':');
        int c2 = s.indexOf('\uff1a'); // fullwidth colon ：
        int idx = -1;
        if (c1 >= 0 && c2 >= 0) {
            idx = Math.min(c1, c2);
        } else {
            idx = Math.max(c1, c2);
        }
        if (idx >= 0 && idx + 1 < s.length()) {
            return s.substring(idx + 1).trim();
        }
        return "";
    }

    // -----------------------------------------------------------------------
    // EventQueue Guard: typing-while-mismatched tracking + Level 2 interception
    // -----------------------------------------------------------------------
    private static class MismatchInfo {
        String risPid;
        String pacsPidsText;
        boolean multiPatient;
        boolean accessionOnly;
        String risAcc;
        String pacsAccsText;
        String pacsDatesText;
    }

    private class GuardEventQueue extends EventQueue {
        private boolean inConfirmDialog = false;
        private int swallowKeyCode = 0;
        private AbstractButton bypassMouseButton = null;

        protected void dispatchEvent(AWTEvent event) {
            if (this.inConfirmDialog) {
                super.dispatchEvent(event);
                return;
            }

            try {
                trackReportEdits(event);
            } catch (Throwable ignored) {
            }

            try {
                if (handleInterception(event)) {
                    return;
                }
            } catch (Throwable ignored) {
                // Fail-open on any unexpected UI error
            }

            super.dispatchEvent(event);
        }

        private void trackReportEdits(AWTEvent event) {
            if (!(event instanceof InputMethodEvent) && !(event instanceof KeyEvent)) {
                return;
            }
            Object src = event.getSource();
            Component target = null;
            if (src instanceof JTextComponent) {
                target = (Component) src;
            } else {
                target = KeyboardFocusManager.getCurrentKeyboardFocusManager().getFocusOwner();
            }
            if (!(target instanceof JTextComponent)) {
                return;
            }
            JTextComponent tc = (JTextComponent) target;
            if (!isMultilineTextComponent(tc) || !tc.isShowing() || !tc.isEditable() || !tc.isEnabled()) {
                return;
            }

            if (event instanceof InputMethodEvent) {
                InputMethodEvent ime = (InputMethodEvent) event;
                AttributedCharacterIterator imeText = ime.getText();
                boolean hasImeChars = (imeText != null && imeText.getEndIndex() > imeText.getBeginIndex());
                if (ime.getCommittedCharacterCount() > 0 || hasImeChars) {
                    reportEditCount++;
                    lastReportEditMs = System.currentTimeMillis();
                }
                return;
            }

            KeyEvent ke = (KeyEvent) event;
            int id = ke.getID();
            if (id == KeyEvent.KEY_TYPED) {
                char ch = ke.getKeyChar();
                if (ch != KeyEvent.CHAR_UNDEFINED
                    && (ke.getModifiers() & (InputEvent.CTRL_MASK | InputEvent.ALT_MASK | InputEvent.META_MASK)) == 0) {
                    if ((ch >= 0x20 && ch != 0x7F) || ch == '\b' || ch == '\n' || ch == '\r' || ch == '\t') {
                        reportEditCount++;
                        lastReportEditMs = System.currentTimeMillis();
                    }
                }
            } else if (id == KeyEvent.KEY_PRESSED) {
                int kc = ke.getKeyCode();
                boolean ctrl = (ke.getModifiers() & InputEvent.CTRL_MASK) != 0;
                if (kc == KeyEvent.VK_BACK_SPACE || kc == KeyEvent.VK_DELETE || kc == KeyEvent.VK_ENTER
                    || (ctrl && (kc == KeyEvent.VK_V || kc == KeyEvent.VK_X))) {
                    reportEditCount++;
                    lastReportEditMs = System.currentTimeMillis();
                }
            }
        }

        private boolean handleInterception(AWTEvent event) {
            if (event instanceof MouseEvent) {
                MouseEvent me = (MouseEvent) event;
                if (me.getID() == MouseEvent.MOUSE_PRESSED
                    && SwingUtilities.isLeftMouseButton(me)
                    && me.getSource() instanceof Component) {
                    Component deep = SwingUtilities.getDeepestComponentAt((Component) me.getSource(), me.getX(), me.getY());
                    final AbstractButton btn = findEnclosingSaveOrSendButton(deep);
                    if (btn != null) {
                        if (btn == this.bypassMouseButton) {
                            this.bypassMouseButton = null;
                            return false;
                        }
                        MismatchInfo mi = checkActiveMismatchOnEdt();
                        if (mi != null) {
                            String label = btn.getText() != null ? btn.getText().trim() : "";
                            boolean proceed = confirmWithModal(btn, label, mi);
                            recordIntercept(label, proceed);
                            if (proceed) {
                                triggerButtonSafely(btn);
                            }
                            return true; // Consume original MOUSE_PRESSED
                        }
                    }
                }
            } else if (event instanceof KeyEvent) {
                KeyEvent ke = (KeyEvent) event;
                int id = ke.getID();
                if (id == KeyEvent.KEY_RELEASED) {
                    if (this.swallowKeyCode != 0 && ke.getKeyCode() == this.swallowKeyCode) {
                        this.swallowKeyCode = 0;
                        return true;
                    }
                } else if (id == KeyEvent.KEY_PRESSED) {
                    int kc = ke.getKeyCode();
                    int mods = ke.getModifiers() & (InputEvent.CTRL_MASK | InputEvent.ALT_MASK | InputEvent.META_MASK | InputEvent.SHIFT_MASK);
                    if (mods == 0 && (kc == KeyEvent.VK_F2 || kc == KeyEvent.VK_F3)) {
                        AbstractButton targetBtn = findShowingSaveOrSendButton(kc);
                        if (targetBtn != null) {
                            MismatchInfo mi = checkActiveMismatchOnEdt();
                            if (mi != null) {
                                String label = (kc == KeyEvent.VK_F2) ? "\u5b58\u6a94(F2)" : "\u5b58\u6a94\u767c\u9001(F3)";
                                Component parentComp = (ke.getSource() instanceof Component) ? (Component) ke.getSource() : targetBtn;
                                boolean proceed = confirmWithModal(parentComp, label, mi);
                                recordIntercept(label, proceed);
                                this.swallowKeyCode = kc;
                                if (proceed) {
                                    triggerButtonSafely(targetBtn);
                                }
                                return true; // Consume original F2/F3 key press
                            }
                        }
                    }
                }
            }
            return false;
        }

        private void triggerButtonSafely(final AbstractButton btn) {
            SwingUtilities.invokeLater(new Runnable() {
                public void run() {
                    try {
                        if (btn.getActionListeners().length > 0 || btn.getAction() != null) {
                            btn.doClick();
                        } else {
                            bypassMouseButton = btn;
                            long now = System.currentTimeMillis();
                            int cx = Math.max(1, btn.getWidth() / 2);
                            int cy = Math.max(1, btn.getHeight() / 2);
                            EventQueue eq = Toolkit.getDefaultToolkit().getSystemEventQueue();
                            eq.postEvent(new MouseEvent(btn, MouseEvent.MOUSE_PRESSED, now, InputEvent.BUTTON1_MASK, cx, cy, 1, false, MouseEvent.BUTTON1));
                            eq.postEvent(new MouseEvent(btn, MouseEvent.MOUSE_RELEASED, now + 10L, InputEvent.BUTTON1_MASK, cx, cy, 1, false, MouseEvent.BUTTON1));
                            eq.postEvent(new MouseEvent(btn, MouseEvent.MOUSE_CLICKED, now + 12L, InputEvent.BUTTON1_MASK, cx, cy, 1, false, MouseEvent.BUTTON1));
                        }
                    } catch (Throwable ignored) {
                    }
                }
            });
        }

        private boolean confirmWithModal(Component parent, String actionLabel, MismatchInfo mi) {
            this.inConfirmDialog = true;
            try {
                return showMismatchConfirmDialog(parent, actionLabel, mi);
            } finally {
                this.inConfirmDialog = false;
            }
        }
    }

    private void recordIntercept(String actionLabel, boolean allowed) {
        this.interceptCount++;
        this.lastInterceptMs = System.currentTimeMillis();
        this.lastInterceptAction = actionLabel != null ? actionLabel : "";
        this.lastInterceptDecision = allowed ? "ALLOWED" : "BLOCKED";
    }

    private MismatchInfo checkActiveMismatchOnEdt() {
        boolean enabled;
        boolean chkAcc;
        long syncMs;
        boolean connected;
        String[] rawPids;
        String[] normPids;
        String[] rawAccs;
        String[] normAccs;
        String[] rawDates;
        String patPath;
        String accPath;

        synchronized (this.pacsLock) {
            enabled = this.interceptEnabled;
            chkAcc = this.checkAccession;
            syncMs = this.lastPacsSyncMs;
            connected = this.pacsConnected;
            rawPids = this.pacsPatientIds;
            normPids = this.pacsNormPatientIds;
            rawAccs = this.pacsAccessions;
            normAccs = this.pacsNormAccessions;
            rawDates = this.pacsStudyDates;
            patPath = this.configuredPatientPath;
            accPath = this.configuredAccessionPath;
        }

        if (!enabled || !connected || normPids == null || normPids.length == 0) {
            return null;
        }
        if (System.currentTimeMillis() - syncMs > 5000L) {
            // Fail-open if Python guard is stopped or stale
            return null;
        }

        List comps = collectShowingComponents();
        CompRecord patComp = findFieldByPathOrLabel(comps, patPath, PATIENT_LABELS);
        String risPid = extractFieldValue(patComp, PATIENT_LABELS);
        String normRisPid = normalizeId(risPid);
        if (normRisPid.length() == 0) {
            return null;
        }

        boolean multi = normPids.length > 1;
        boolean mismatch = multi || !normPids[0].equals(normRisPid);
        if (mismatch) {
            MismatchInfo mi = new MismatchInfo();
            mi.risPid = risPid;
            mi.multiPatient = multi;
            mi.accessionOnly = false;
            mi.pacsPidsText = joinArray(rawPids, ", ");
            return mi;
        }

        if (chkAcc && normAccs != null && normAccs.length > 0) {
            CompRecord accComp = findFieldByPathOrLabel(comps, accPath, ACCESSION_LABELS);
            String risAcc = extractFieldValue(accComp, ACCESSION_LABELS);
            String normRisAcc = normalizeId(risAcc);
            if (normRisAcc.length() > 0 && !accessionMatchesAny(normRisAcc, normAccs)) {
                MismatchInfo mi = new MismatchInfo();
                mi.risPid = risPid;
                mi.multiPatient = false;
                mi.accessionOnly = true;
                mi.risAcc = risAcc;
                mi.pacsAccsText = joinArray(rawAccs, ", ");
                mi.pacsDatesText = joinArray(rawDates, ", ");
                return mi;
            }
        }
        return null;
    }

    private static boolean accessionMatchesAny(String normRisAcc, String[] pacsNormAccs) {
        for (int i = 0; i < pacsNormAccs.length; i++) {
            String pa = pacsNormAccs[i];
            if (pa == null || pa.length() == 0) {
                continue;
            }
            if (normRisAcc.equals(pa)) {
                return true;
            }
            String coreRis = normalizeAcc(normRisAcc);
            if (coreRis.length() > 0 && coreRis.equals(normalizeAcc(pa))) {
                return true;
            }
            if (normRisAcc.length() >= 8 && pa.length() >= 8
                && (pa.indexOf(normRisAcc) >= 0 || normRisAcc.indexOf(pa) >= 0)) {
                return true;
            }
        }
        return false;
    }

    private static String joinArray(String[] arr, String sep) {
        if (arr == null || arr.length == 0) {
            return "";
        }
        StringBuffer sb = new StringBuffer();
        for (int i = 0; i < arr.length; i++) {
            if (i > 0) {
                sb.append(sep);
            }
            sb.append(arr[i]);
        }
        return sb.toString();
    }

    private static boolean showMismatchConfirmDialog(Component parent, String actionLabel, MismatchInfo mi) {
        Window owner = parent != null ? SwingUtilities.getWindowAncestor(parent) : null;
        if (owner == null) {
            Frame[] frames = Frame.getFrames();
            if (frames != null) {
                for (int i = 0; i < frames.length; i++) {
                    if (frames[i] != null && frames[i].isShowing()) {
                        owner = frames[i];
                        break;
                    }
                }
            }
        }

        String title = "PACS / RIS \u75c5\u4eba\u4e0d\u4e00\u81f4\u6514\u622a";
        String msg;
        if (mi.accessionOnly) {
            title = "PACS / RIS \u6aa2\u67e5\u55ae\u865f\u4e0d\u4e00\u81f4\uff08\u53ef\u80fd\u770b\u6210\u820a\u7247\uff09";
            String dateLine = (mi.pacsDatesText != null && mi.pacsDatesText.length() > 0)
                ? ("PACS \u53ef\u898b\u65e5\u671f: " + mi.pacsDatesText + "\n")
                : "";
            msg = "\u6ce8\u610f\uff1a\u75c5\u6b77\u865f\u76f8\u540c\uff0c\u4f46 RIS \u6aa2\u67e5\u55ae\u865f\u4e0d\u5728 PACS \u76ee\u524d\u53ef\u898b\u8996\u7a97\u4e2d\uff01\n\n"
                + "\u75c5\u6b77\u865f: " + mi.risPid + "\n"
                + "RIS \u6aa2\u67e5\u55ae\u865f: " + mi.risAcc + "\n"
                + "PACS \u53ef\u898b\u55ae\u865f: " + mi.pacsAccsText + "\n"
                + dateLine + "\n"
                + "\u78ba\u5b9a\u8981\u57f7\u884c\u300c" + actionLabel + "\u300d\u55ce\uff1f";
        } else if (mi.multiPatient) {
            msg = "\u8b66\u544a\uff1aPACS \u756b\u9762\u540c\u6642\u958b\u555f\u4e86\u591a\u4f4d\u75c5\u4eba\uff0c\u4e14\u8207 RIS \u75c5\u6b77\u865f\u4e0d\u4e00\u81f4\uff01\n\n"
                + "RIS \u75c5\u6b77\u865f: " + mi.risPid + "\n"
                + "PACS \u75c5\u6b77\u865f: " + mi.pacsPidsText + "\n\n"
                + "\u78ba\u5b9a\u8981\u57f7\u884c\u300c" + actionLabel + "\u300d\u55ce\uff1f";
        } else {
            msg = "\u8b66\u544a\uff1aPACS \u8207 RIS \u75c5\u4eba\u4e0d\u4e00\u81f4\uff01\n\n"
                + "RIS \u75c5\u6b77\u865f: " + mi.risPid + "\n"
                + "PACS \u75c5\u6b77\u865f: " + mi.pacsPidsText + "\n\n"
                + "\u78ba\u5b9a\u8981\u57f7\u884c\u300c" + actionLabel + "\u300d\u55ce\uff1f";
        }

        Object[] options = new Object[] {
            "\u53d6\u6d88 (\u4e0d\u9001\u51fa)",
            "\u4ecd\u7136\u57f7\u884c"
        };
        int choice = JOptionPane.showOptionDialog(
            owner,
            msg,
            title,
            JOptionPane.DEFAULT_OPTION,
            JOptionPane.WARNING_MESSAGE,
            null,
            options,
            options[0]
        );
        return choice == 1;
    }

    private static AbstractButton findEnclosingSaveOrSendButton(Component c) {
        while (c != null) {
            if (c instanceof AbstractButton) {
                AbstractButton btn = (AbstractButton) c;
                if (btn.isShowing() && btn.isEnabled() && isSaveOrSendButton(btn)) {
                    return btn;
                }
                return null;
            }
            c = c.getParent();
        }
        return null;
    }

    private static boolean isSaveOrSendButton(AbstractButton btn) {
        if (btn == null) {
            return false;
        }
        String t = btn.getText();
        if (t == null) {
            return false;
        }
        t = t.trim();
        if (t.length() == 0 || t.indexOf("\u66ab\u5b58") >= 0) { // exclude 暫存
            return false;
        }
        return t.indexOf("\u5b58\u6a94") >= 0 || t.indexOf("\u767c\u9001") >= 0; // 存檔 / 發送
    }

    private AbstractButton findShowingSaveOrSendButton(int keyCode) {
        String keyHint = (keyCode == KeyEvent.VK_F2) ? "F2" : "F3";
        List comps = collectShowingComponents();
        for (int i = 0; i < comps.size(); i++) {
            CompRecord cr = (CompRecord) comps.get(i);
            if (cr.comp instanceof AbstractButton) {
                AbstractButton btn = (AbstractButton) cr.comp;
                if (btn.isEnabled() && isSaveOrSendButton(btn)) {
                    String t = btn.getText();
                    if (t != null && t.toUpperCase().indexOf(keyHint) >= 0) {
                        return btn;
                    }
                }
            }
        }
        return null;
    }

    private static String[] asStringArray(Object o) {
        if (!(o instanceof List)) {
            return new String[0];
        }
        List list = (List) o;
        List out = new ArrayList();
        for (int i = 0; i < list.size(); i++) {
            Object item = list.get(i);
            if (item instanceof String) {
                String s = ((String) item).trim();
                if (s.length() > 0) {
                    out.add(s);
                }
            }
        }
        return (String[]) out.toArray(new String[out.size()]);
    }

    private static String[] normalizeUniqueArray(String[] raw) {
        if (raw == null || raw.length == 0) {
            return new String[0];
        }
        List out = new ArrayList();
        for (int i = 0; i < raw.length; i++) {
            String n = normalizeId(raw[i]);
            if (n.length() > 0 && !out.contains(n)) {
                out.add(n);
            }
        }
        return (String[]) out.toArray(new String[out.size()]);
    }

    // -----------------------------------------------------------------------
    // Helpers
    // -----------------------------------------------------------------------
    static final int EDT_DONE = 0;
    /** Timed out before the task started; it has been cancelled and will never run. */
    static final int EDT_CANCELLED = 1;
    /** The task started but did not finish in time: its effect is unknown. */
    static final int EDT_OUTCOME_UNKNOWN = 2;

    private static final int TASK_PENDING = 0;
    private static final int TASK_STARTED = 1;
    private static final int TASK_CANCELLED = 2;

    /**
     * Run task on the Swing EDT. If the EDT is still busy after timeoutMs, the queued task is
     * cancelled atomically (it can never run later), so a reported timeout always means
     * "nothing happened". A task that already started is awaited for startedGraceMs more and
     * its real outcome is reported.
     */
    private static int runOnEdt(final Runnable task, long timeoutMs, long startedGraceMs) {
        if (SwingUtilities.isEventDispatchThread()) {
            task.run();
            return EDT_DONE;
        }
        final Object lock = new Object();
        final int[] state = new int[] { TASK_PENDING };
        final boolean[] done = new boolean[] { false };
        SwingUtilities.invokeLater(new Runnable() {
            public void run() {
                synchronized (lock) {
                    if (state[0] == TASK_CANCELLED) {
                        return;
                    }
                    state[0] = TASK_STARTED;
                }
                try {
                    task.run();
                } finally {
                    synchronized (lock) {
                        done[0] = true;
                        lock.notifyAll();
                    }
                }
            }
        });
        long deadline = System.currentTimeMillis() + timeoutMs;
        boolean graceApplied = false;
        synchronized (lock) {
            while (!done[0]) {
                long rem = deadline - System.currentTimeMillis();
                if (rem <= 0) {
                    if (state[0] == TASK_PENDING) {
                        state[0] = TASK_CANCELLED;
                        return EDT_CANCELLED;
                    }
                    if (graceApplied) {
                        return EDT_OUTCOME_UNKNOWN;
                    }
                    graceApplied = true;
                    deadline = System.currentTimeMillis() + startedGraceMs;
                    continue;
                }
                try {
                    lock.wait(rem);
                } catch (InterruptedException ie) {
                    if (state[0] == TASK_PENDING) {
                        state[0] = TASK_CANCELLED;
                        return EDT_CANCELLED;
                    }
                    return EDT_OUTCOME_UNKNOWN;
                }
            }
        }
        return EDT_DONE;
    }

    private static String normalizeNewlines(String s) {
        if (s == null) {
            return "";
        }
        return replaceAll(replaceAll(s, "\r\n", "\n"), "\r", "\n");
    }

    /**
     * True when both components sit in the same window and, if inside a tabbed pane, in the
     * same tab. Stops a write landing in another report tab/window than the verified IDs.
     */
    private static boolean sameReportPanel(Component a, Component b) {
        if (a == null || b == null) {
            return false;
        }
        Window wa = SwingUtilities.getWindowAncestor(a);
        Window wb = SwingUtilities.getWindowAncestor(b);
        if (wa == null || wa != wb) {
            return false;
        }
        Component ta = tabChildOf(a);
        Component tb = tabChildOf(b);
        return ta == tb;
    }

    /** The tab content component of the nearest JTabbedPane above c, or null if none. */
    private static Component tabChildOf(Component c) {
        Component child = c;
        Container parent = c.getParent();
        while (parent != null) {
            if (parent instanceof JTabbedPane) {
                return child;
            }
            child = parent;
            parent = parent.getParent();
        }
        return null;
    }

    private static String safeGetText(JTextComponent tc) {
        try {
            String t = tc.getText();
            return t != null ? t : "";
        } catch (Throwable t) {
            return "";
        }
    }

    private static String shortClassName(String full) {
        if (full == null) {
            return "Unknown";
        }
        int dot = full.lastIndexOf('.');
        return dot >= 0 ? full.substring(dot + 1) : full;
    }

    private static String maskValue(String s) {
        if (s == null || s.length() == 0) {
            return "";
        }
        boolean allDigits = true;
        for (int i = 0; i < s.length(); i++) {
            char ch = s.charAt(i);
            if (ch < '0' || ch > '9') {
                allDigits = false;
                break;
            }
        }
        if (allDigits) {
            return "<digits:" + s.length() + ">";
        }
        return "<len:" + s.length() + ">";
    }

    private static String normalizeId(String s) {
        if (s == null) {
            return "";
        }
        StringBuffer sb = new StringBuffer();
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (!Character.isWhitespace(c) && c != '-') {
                sb.append(Character.toUpperCase(c));
            }
        }
        return sb.toString();
    }

    /** Exam number without its letter prefix: "EX-123456789" / "OX123456789" -> "123456789". */
    private static String normalizeAcc(String s) {
        String n = normalizeId(s);
        int k = 0;
        while (k < n.length() && Character.isLetter(n.charAt(k))) {
            k++;
        }
        return k < n.length() ? n.substring(k) : n;
    }

    /** Like normalizeId, but all-digit chart numbers ignore leading zeros. */
    private static String normalizePid(String s) {
        String n = normalizeId(s);
        if (n.length() == 0) {
            return n;
        }
        for (int i = 0; i < n.length(); i++) {
            if (!Character.isDigit(n.charAt(i))) {
                return n;
            }
        }
        int k = 0;
        while (k < n.length() - 1 && n.charAt(k) == '0') {
            k++;
        }
        return n.substring(k);
    }

    private static String generateToken(int numBytes) {
        SecureRandom rng = new SecureRandom();
        byte[] buf = new byte[numBytes];
        rng.nextBytes(buf);
        StringBuffer sb = new StringBuffer(numBytes * 2);
        String hex = "0123456789abcdef";
        for (int i = 0; i < buf.length; i++) {
            int v = buf[i] & 0xFF;
            sb.append(hex.charAt(v >>> 4));
            sb.append(hex.charAt(v & 0x0F));
        }
        return sb.toString();
    }

    private static boolean constantTimeEquals(String a, String b) {
        if (a == null || b == null || a.length() != b.length()) {
            return false;
        }
        int diff = 0;
        for (int i = 0; i < a.length(); i++) {
            diff |= (a.charAt(i) ^ b.charAt(i));
        }
        return diff == 0;
    }

    private void writeStateFile(int port, String token) {
        try {
            Map m = new HashMap();
            m.put("port", new Integer(port));
            m.put("token", token);
            m.put("javaVersion", System.getProperty("java.version"));
            m.put("startedMs", new Long(System.currentTimeMillis()));
            String json = JsonCodec.stringify(m);
            File parent = this.stateFile.getParentFile();
            if (parent != null && !parent.exists()) {
                parent.mkdirs();
            }
            PrintWriter pw = new PrintWriter(
                new OutputStreamWriter(new FileOutputStream(this.stateFile, false), "UTF-8")
            );
            pw.println(json);
            pw.close();
        } catch (Throwable ignored) {
        }
    }

    private static void cleanupStateFile(File file, String myToken) {
        try {
            if (file == null || !file.exists()) {
                return;
            }
            // Only remove if it still belongs to this instance
            BufferedReader br = new BufferedReader(
                new InputStreamReader(new java.io.FileInputStream(file), "UTF-8")
            );
            String line = br.readLine();
            br.close();
            if (line != null && line.indexOf(myToken) >= 0) {
                file.delete();
            }
        } catch (Throwable ignored) {
        }
    }

    private static String errorJson(String msg) {
        Map m = new HashMap();
        m.put("ok", Boolean.FALSE);
        m.put("error", msg);
        return JsonCodec.stringify(m);
    }

    private static String asString(Object o) {
        return (o instanceof String) ? (String) o : null;
    }

    private static boolean asBool(Object o, boolean defaultVal) {
        if (o instanceof Boolean) {
            return ((Boolean) o).booleanValue();
        }
        return defaultVal;
    }

    // -----------------------------------------------------------------------
    // Minimal zero-dependency JSON parser & serializer (Java 1.4 compatible)
    // -----------------------------------------------------------------------
    private static class JsonCodec {
        private final String s;
        private int pos;

        private JsonCodec(String s) {
            this.s = s;
            this.pos = 0;
        }

        public static Object parse(String s) {
            JsonCodec p = new JsonCodec(s);
            Object v = p.readValue();
            p.skipWs();
            return v;
        }

        private void skipWs() {
            while (pos < s.length()) {
                char c = s.charAt(pos);
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
                    pos++;
                } else {
                    break;
                }
            }
        }

        private Object readValue() {
            skipWs();
            if (pos >= s.length()) {
                throw new IllegalArgumentException("Unexpected end");
            }
            char c = s.charAt(pos);
            if (c == '{') {
                return readObject();
            }
            if (c == '[') {
                return readArray();
            }
            if (c == '"') {
                return readString();
            }
            if (c == 't' && s.startsWith("true", pos)) {
                pos += 4;
                return Boolean.TRUE;
            }
            if (c == 'f' && s.startsWith("false", pos)) {
                pos += 5;
                return Boolean.FALSE;
            }
            if (c == 'n' && s.startsWith("null", pos)) {
                pos += 4;
                return null;
            }
            return readNumber();
        }

        private Map readObject() {
            Map m = new HashMap();
            pos++; // '{'
            skipWs();
            if (pos < s.length() && s.charAt(pos) == '}') {
                pos++;
                return m;
            }
            while (pos < s.length()) {
                skipWs();
                String key = readString();
                skipWs();
                if (pos >= s.length() || s.charAt(pos) != ':') {
                    throw new IllegalArgumentException("Expected ':'");
                }
                pos++;
                Object val = readValue();
                m.put(key, val);
                skipWs();
                if (pos < s.length() && s.charAt(pos) == ',') {
                    pos++;
                } else if (pos < s.length() && s.charAt(pos) == '}') {
                    pos++;
                    return m;
                } else {
                    throw new IllegalArgumentException("Malformed object");
                }
            }
            throw new IllegalArgumentException("Unterminated object");
        }

        private List readArray() {
            List list = new ArrayList();
            pos++; // '['
            skipWs();
            if (pos < s.length() && s.charAt(pos) == ']') {
                pos++;
                return list;
            }
            while (pos < s.length()) {
                list.add(readValue());
                skipWs();
                if (pos < s.length() && s.charAt(pos) == ',') {
                    pos++;
                } else if (pos < s.length() && s.charAt(pos) == ']') {
                    pos++;
                    return list;
                } else {
                    throw new IllegalArgumentException("Malformed array");
                }
            }
            throw new IllegalArgumentException("Unterminated array");
        }

        private String readString() {
            if (s.charAt(pos) != '"') {
                throw new IllegalArgumentException("Expected '\"'");
            }
            pos++;
            StringBuffer sb = new StringBuffer();
            while (pos < s.length()) {
                char c = s.charAt(pos++);
                if (c == '"') {
                    return sb.toString();
                }
                if (c == '\\') {
                    if (pos >= s.length()) {
                        throw new IllegalArgumentException("Bad escape");
                    }
                    char e = s.charAt(pos++);
                    if (e == '"' || e == '\\' || e == '/') {
                        sb.append(e);
                    } else if (e == 'b') {
                        sb.append('\b');
                    } else if (e == 'f') {
                        sb.append('\f');
                    } else if (e == 'n') {
                        sb.append('\n');
                    } else if (e == 'r') {
                        sb.append('\r');
                    } else if (e == 't') {
                        sb.append('\t');
                    } else if (e == 'u') {
                        if (pos + 4 > s.length()) {
                            throw new IllegalArgumentException("Bad unicode escape");
                        }
                        int code = Integer.parseInt(s.substring(pos, pos + 4), 16);
                        sb.append((char) code);
                        pos += 4;
                    } else {
                        sb.append(e);
                    }
                } else {
                    sb.append(c);
                }
            }
            throw new IllegalArgumentException("Unterminated string");
        }

        private Number readNumber() {
            int start = pos;
            if (s.charAt(pos) == '-') {
                pos++;
            }
            while (pos < s.length()) {
                char c = s.charAt(pos);
                if ((c >= '0' && c <= '9') || c == '.' || c == 'e' || c == 'E' || c == '+' || c == '-') {
                    pos++;
                } else {
                    break;
                }
            }
            String numStr = s.substring(start, pos);
            if (numStr.indexOf('.') >= 0 || numStr.indexOf('e') >= 0 || numStr.indexOf('E') >= 0) {
                return Double.valueOf(numStr);
            }
            return Long.valueOf(numStr);
        }

        public static String stringify(Object obj) {
            StringBuffer sb = new StringBuffer();
            writeJson(obj, sb);
            return sb.toString();
        }

        private static void writeJson(Object obj, StringBuffer sb) {
            if (obj == null) {
                sb.append("null");
            } else if (obj instanceof Boolean || obj instanceof Number) {
                sb.append(obj.toString());
            } else if (obj instanceof String) {
                writeString((String) obj, sb);
            } else if (obj instanceof Map) {
                Map m = (Map) obj;
                sb.append('{');
                Iterator it = m.entrySet().iterator();
                boolean first = true;
                while (it.hasNext()) {
                    Map.Entry e = (Map.Entry) it.next();
                    if (!first) {
                        sb.append(',');
                    }
                    first = false;
                    writeString(String.valueOf(e.getKey()), sb);
                    sb.append(':');
                    writeJson(e.getValue(), sb);
                }
                sb.append('}');
            } else if (obj instanceof List) {
                List list = (List) obj;
                sb.append('[');
                for (int i = 0; i < list.size(); i++) {
                    if (i > 0) {
                        sb.append(',');
                    }
                    writeJson(list.get(i), sb);
                }
                sb.append(']');
            } else {
                writeString(obj.toString(), sb);
            }
        }

        private static void writeString(String str, StringBuffer sb) {
            sb.append('"');
            for (int i = 0; i < str.length(); i++) {
                char c = str.charAt(i);
                if (c == '"') {
                    sb.append("\\\"");
                } else if (c == '\\') {
                    sb.append("\\\\");
                } else if (c == '\b') {
                    sb.append("\\b");
                } else if (c == '\f') {
                    sb.append("\\f");
                } else if (c == '\n') {
                    sb.append("\\n");
                } else if (c == '\r') {
                    sb.append("\\r");
                } else if (c == '\t') {
                    sb.append("\\t");
                } else if (c < 0x20) {
                    String hex = Integer.toHexString(c);
                    sb.append("\\u");
                    for (int k = hex.length(); k < 4; k++) {
                        sb.append('0');
                    }
                    sb.append(hex);
                } else {
                    sb.append(c);
                }
            }
            sb.append('"');
        }
    }
}
