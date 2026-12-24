package risbridge;

import java.awt.AWTEvent;
import java.awt.Component;
import java.awt.Container;
import java.awt.Dialog;
import java.awt.Dimension;
import java.awt.EventQueue;
import java.awt.Frame;
import java.awt.KeyboardFocusManager;
import java.awt.Label;
import java.awt.Point;
import java.awt.TextComponent;
import java.awt.Toolkit;
import java.awt.Window;
import java.awt.event.ActionListener;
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
import java.security.MessageDigest;
import java.security.PrivilegedAction;
import java.security.SecureRandom;
import java.text.AttributedCharacterIterator;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import javax.swing.AbstractButton;
import javax.swing.JButton;
import javax.swing.JComboBox;
import javax.swing.JComponent;
import javax.swing.JEditorPane;
import javax.swing.JLabel;
import javax.swing.JMenu;
import javax.swing.JMenuItem;
import javax.swing.JOptionPane;
import javax.swing.JTabbedPane;
import javax.swing.JTable;
import javax.swing.JTextArea;
import javax.swing.JTextPane;
import javax.swing.SwingUtilities;
import javax.swing.border.Border;
import javax.swing.border.CompoundBorder;
import javax.swing.border.TitledBorder;
import javax.swing.text.BadLocationException;
import javax.swing.text.Document;
import javax.swing.text.JTextComponent;

/**
 * Pure Java 1.4.2 Assistive Technology bridge for Swing/AWT RIS clients.
 * - Loaded automatically by JRE 1.4.2 via lib/accessibility.properties.
 * - Listens ONLY on 127.0.0.1 ephemeral port with random per-session token.
 * - Never blocks or crashes the host RIS application.
 */
public class RisBridgeAgent {

    private static final int AGENT_VERSION = 17;
    /** The worklist row may carry the PACS image form: the screen accession with this suffix. */
    private static final String PACS_SUFFIX = "001";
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
            // Callers test these, not the version: Rad-Soon numbers its own builds of this agent.
            result.put("capabilities", capabilities());
            return result;
        }
        if ("stage_draft".equals(cmd)) {
            return runStageDraft(req); // several EDT tasks of its own, always a receipt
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
                    } else if ("probe_staging".equals(cmd)) {
                        handleProbeStaging(req, result);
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
            // As stored in the row, before the choice above (same names as Rad-Soon's agent v12).
            result.put("rawAccessNo", accessNo);
            result.put("imageAccessNo", imgAcc);
            result.put("patientName", patName);
            result.put("nationalId", natId);
            result.put("birthDate", birthDate);
            result.put("examDate", examDate);
            result.put("examCode", examCode);
            result.put("orderName", orderName);
            result.put("orderNameAttr", orderNameAttr);
            result.put("orderNames", orderNames(panel, row));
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
        return joinNames(listedOrderNames(panel));
    }

    /** The different order names in that table, or none. */
    private static List listedOrderNames(Component panel) {
        List names = new ArrayList();
        try {
            JTable table = findOrderListTable(panel);
            if (table == null) {
                return names;
            }
            int col = orderListColumn(table);
            if (col < 0) {
                if (table.getColumnCount() != 1) {
                    return names;
                }
                col = 0;
            }
            for (int r = 0; r < table.getRowCount(); r++) {
                Object val = table.getValueAt(r, col);
                String s = val != null ? val.toString().trim() : "";
                if (s.length() > 0 && !names.contains(s)) {
                    names.add(s);
                }
            }
            return names;
        } catch (Throwable ignored) {
            return new ArrayList();
        }
    }

    private static String joinNames(List names) {
        StringBuffer sb = new StringBuffer();
        for (int i = 0; i < names.size(); i++) {
            if (i > 0) {
                sb.append('\u3001'); // 、
            }
            sb.append((String) names.get(i));
        }
        return sb.toString();
    }

    /**
     * Every different order name the order list and the row's own known attributes give for the
     * current order. Staging needs exactly one; several mean it cannot tell which exam this is.
     */
    private static List orderNames(Component panel, Object row) {
        List names = listedOrderNames(panel);
        for (int i = 0; row != null && i < ORDER_NAME_ATTRS.length; i++) {
            String s = readRowAttr(row, ORDER_NAME_ATTRS[i]);
            if (s.length() > 0 && !names.contains(s)) {
                names.add(s);
            }
        }
        return names;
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
        if (isReadOnly()) {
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
        // The caller claimed one order: the panel that holds this editor must show exactly that one,
        // on the screen and in its worklist row, in the same event as the write below.
        if (req.get("order") != null) {
            String problem = req.get("order") instanceof Map
                ? exactOrderProblem((Map) req.get("order"), tc, patComp, accComp) : "ORDER_INVALID";
            if (problem.length() > 0) {
                result.put("ok", Boolean.FALSE);
                result.put("error", "ORDER_CHANGED");
                result.put("reason", problem);
                return;
            }
            result.put("orderVerified", Boolean.TRUE);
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
    // Staging probe (read-only) and single-case staging (暫存)
    // -----------------------------------------------------------------------
    private static final int PROFILE_SCHEMA = 3; // 1 was for the comparison only, 2 did not name the editor
    private static final int PROBE_SCHEMA = 1;
    private static final String[] PROFILE_CHECKS = new String[] { "probe", "step2", "step3" };

    private static final String OUTCOME_STAGED = "staged";
    private static final String OUTCOME_NOT_EXECUTED = "not_executed";
    private static final String OUTCOME_AMBIGUOUS = "ambiguous";

    /** How long to watch the same row for its staged status after the click. */
    private static final long RECEIPT_WAIT_MS = 5000L;
    private static final long RECEIPT_POLL_MS = 300L;

    private static final String STAGE_WORD = "\u66ab\u5b58"; // 暫存
    /** Never part of a staging button, once the word 暫存(檔) itself is taken out. */
    private static final String[] FORBIDDEN_LABEL = new String[] {
        "\u5b58\u6a94", "\u5132\u5b58", "\u767c\u9001", "\u50b3\u9001", "\u9001\u51fa", "\u7c3d", "\u6838\u767c", "\u5b8c\u6210", "\u6b63\u5f0f", // 存檔 儲存 發送 傳送 送出 簽 核發 完成 正式
        "\u53d6\u6d88", "\u522a\u9664", "\u6e05\u9664", "\u8b80\u53d6", "\u8f09\u5165", "\u9084\u539f", "\u5168\u90e8", "\u6279\u6b21", // 取消 刪除 清除 讀取 載入 還原 全部 批次
        "F2", "F3", "SAVE", "SEND", "SIGN", "FINAL", "SUBMIT", "CANCEL"
    };
    /** Programmatic names may well say "saveTemp", so plain SAVE is allowed there. */
    private static final String[] FORBIDDEN_COMMAND = new String[] {
        "\u767c\u9001", "\u50b3\u9001", "\u9001\u51fa", "\u7c3d", "\u6838\u767c", "\u5b8c\u6210", "\u6b63\u5f0f", // 發送 傳送 送出 簽 核發 完成 正式
        "F2", "F3", "SEND", "SIGN", "FINAL", "SUBMIT", "CANCEL"
    };

    /** The two template lines the physician's formal report replaces later. */
    private static final String MARKER_1 =
        "> No evident mass lesion, suspicious calcification, architectural distortion are identified.";
    private static final String MARKER_2 =
        "> Small lymph nodes in the bilateral axilla, benign finding is considered.";

    private static final String COMPARISON_YES = "> Comparison with previous study: Yes:";
    private static final String[] COMPARISON_NO = new String[] {
        "> Comparison with previous study: No \u7b2c\u4e00\u6b21\u7be9\u6aa2", // 第一次篩檢
        "> Comparison with previous study: No \u7121\u6cd5\u53d6\u5f97\u820a\u7247" // 無法取得舊片
    };
    private static final int MAX_COMPARISON_ROWS = 3;
    private static final String GRADE_EXTERNAL = "\u5916\u9662\u7247"; // 外院片
    private static final Pattern COMPARISON_ROW = Pattern.compile(
        ">    20[0-9]{2}/[0-9]{2}/[0-9]{2}(?: : (?:BI-RADS category (?:0|1|2|3|4|4A|4B|4C|5|6)|\u5916\u9662\u7247))?"); // 外院片

    // The assistant's text. right-pc/app/report_generator.py (exam_protocol, staged_report) decides
    // the wording from the order name; this side only accepts what that gives for the same name.
    private static final String ORDER_SELF_PAID = "\u81ea\u8cbb"; // 自費
    private static final String ORDER_HIGH_RISK = "\u9ad8\u98a8\u96aa"; // 高風險
    private static final String[] ORDER_SCREENING = new String[] {
        "\u4e73\u623f\u651d\u5f71", "\u5de1\u8ff4\u8eca", "\u4e73\u7be9", "\u4e73\u764c\u7be9\u6aa2" // 乳房攝影 巡迴車 乳篩 乳癌篩檢
    };
    private static final String[] STAGE_SIDES = new String[] { "bilateral breasts", "right breast", "left breast" };
    private static final String STAGE_OPENING_TAIL =
        " on both craniocaudal and mediolateral oblique views was performed smoothly. It reveals:";
    private static final String STAGE_TECHNIQUE = "> technique: ";
    private static final String[][] STAGE_PROTOCOLS = new String[][] {
        { "Mammography", "Full-Field Digital Mammography + digital breast tomosynthesis (3D)" },
        { "Screening mammography", "conventional 2D + digital breast tomosynthesis (3D) + synthesized 2D (s2D)" },
        { "Screening mammography", "Full-Field Digital Mammography" },
        { "Diagnostic mammography", "" },
        { "Mammography", "" }
    };
    private static final String STAGE_DENSITY_BOTH =
        "> Breast density: C - The breasts are heterogeneously dense, which may obscure small masses.";
    private static final String STAGE_DENSITY_ONE =
        "> Breast density: C - The breast is heterogeneously dense, which may obscure small masses.";

    // Recognised lines of the mammography template, compared in lower case without ">".
    private static final Pattern LINE_OPENING = Pattern.compile(
        "(?:screening |diagnostic )?mammography of (?:the )?(?:left breast|right breast|bilateral breasts?)"
        + " on both craniocaudal and mediolateral oblique views was performed smoothly\\. it reveals:");
    private static final Pattern LINE_TECHNIQUE = Pattern.compile(
        "technique: (?:conventional 2d \\+ digital breast tomosynthesis \\(3d\\) \\+ synthesized 2d \\(s2d\\)"
        + "|full-field digital mammography(?: \\+ digital breast tomosynthesis \\(3d\\))?)");
    private static final Pattern LINE_COMPOSITION = Pattern.compile(
        "breast (?:composition categories|density): [a-d] - [a-z ,]+\\.");
    private static final Pattern LINE_COMPARISON = Pattern.compile(
        "comparison with previous study(?::\\s*(?:yes:?|no (?:\u7b2c\u4e00\u6b21\u7be9\u6aa2|\u7121\u6cd5\u53d6\u5f97\u820a\u7247|\u7121\u6cd5\u7372\u77e5\u662f\u5426\u6709\u820a\u7247" // 第一次篩檢無法取得舊片無法獲知是否有舊片
        + "|\u7b2c\u4e00\u6b21\u7be9\u6aa2/\u7121\u6cd5\u53d6\u5f97\u820a\u7247/\u7121\u6cd5\u7372\u77e5\u662f\u5426\u6709\u820a\u7247yes:)))?"); // 第一次篩檢無法取得舊片無法獲知是否有舊片
    private static final Pattern LINE_COMPARISON_ITEM = Pattern.compile(
        "20[0-9]{0,2}/[0-9]{0,2}/[0-9]{0,2}\\s*:?\\s*(?:bi-rads category\\s*[0-6]?[abc]?|\u5916\u9662\u7247)?"); // 外院片

    /** Words a control label may consist of. Any other label is reported only by its length. */
    private static final String[] LABEL_WORDS = new String[] {
        "\u66ab\u5b58\u6a94", "\u66ab\u5b58", "\u5b58\u6a94", "\u5132\u5b58", "\u767c\u9001", "\u9001\u51fa", "\u50b3\u9001", "\u7c3d\u6838", "\u7c3d\u7ae0", "\u7c3d\u540d", "\u6838\u767c", "\u78ba\u8a8d", "\u78ba\u5b9a", // 暫存檔 暫存 存檔 儲存 發送 送出 傳送 簽核 簽章 簽名 核發 確認 確定
        "\u53d6\u6d88", "\u95dc\u9589", "\u96e2\u958b", "\u7d50\u675f", "\u958b\u555f", "\u958b\u59cb", "\u5b8c\u6210", "\u5217\u5370", "\u9810\u89bd", "\u67e5\u8a62", "\u641c\u5c0b", "\u91cd\u65b0", "\u6574\u7406", // 取消 關閉 離開 結束 開啟 開始 完成 列印 預覽 查詢 搜尋 重新 整理
        "\u66f4\u65b0", "\u65b0\u589e", "\u4fee\u6539", "\u7de8\u8f2f", "\u522a\u9664", "\u6e05\u9664", "\u6e05\u7a7a", "\u8907\u88fd", "\u8cbc\u4e0a", "\u5fa9\u539f", "\u9084\u539f", "\u7bc4\u672c", "\u7247\u8a9e", // 更新 新增 修改 編輯 刪除 清除 清空 複製 貼上 復原 還原 範本 片語
        "\u532f\u51fa", "\u532f\u5165", "\u9078\u53d6", "\u5168\u9078", "\u9078\u55ae", "\u4e0a\u4e00", "\u4e0b\u4e00", "\u524d\u4e00", "\u5f8c\u4e00", "\u9396\u5b9a", "\u89e3\u9396", "\u89e3\u9664", "\u5831\u544a", // 匯出 匯入 選取 全選 選單 上一 下一 前一 後一 鎖定 解鎖 解除 報告
        "\u5f71\u50cf", "\u6b77\u53f2", "\u820a\u7247", "\u6e05\u55ae", "\u5de5\u4f5c", "\u8a2d\u5b9a", "\u767b\u5165", "\u767b\u51fa", "\u8aaa\u660e", "\u75c5\u4eba", "\u500b\u6848", "\u6aa2\u67e5", "\u6aa2\u55ae", // 影像 歷史 舊片 清單 工作 設定 登入 登出 說明 病人 個案 檢查 檢單
        "\u91ab\u4ee4", "\u8cc7\u6599", "\u756b\u9762", "\u8996\u7a97", "\u6b63\u5f0f", "\u5168\u90e8", "\u672c\u6b21", "\u524d\u6b21", "\u8b80\u53d6", "\u8f09\u5165", "\u5167\u5bb9", "\u529f\u80fd", "\u7cfb\u7d71", // 醫令 資料 畫面 視窗 正式 全部 本次 前次 讀取 載入 內容 功能 系統
        "\u7b46", "\u9801", "\u6a94", "\u4e26", "\u53ca", "\u662f", "\u5426", // 筆 頁 檔 並 及 是 否
        "TEMPORARY", "TEMPLATE", "TEMP", "TMP", "DRAFT", "SAVE", "STAGING", "STAGE", "SEND", "SUBMIT", "SIGN",
        "FINAL", "OK", "CANCEL", "CLOSE", "EXIT", "PRINT", "PREVIEW", "QUERY", "SEARCH", "REFRESH", "RELOAD",
        "NEW", "EDIT", "DELETE", "CLEAR", "COPY", "PASTE", "UNDO", "REDO", "EXPORT", "IMPORT", "UNLOCK", "LOCK",
        "REPORT", "IMAGE", "HISTORY", "WORKLIST", "LIST", "SETTING", "LOGIN", "LOGOUT", "HELP", "NEXT", "PREV",
        "YES", "NO", "BUTTON", "BTN", "CMD", "MENU", "ITEM", "ACTION", "EXAM", "FILE"
    };
    /** Report states a worklist status may spell out. */
    private static final String[] STATUS_WORDS = new String[] {
        "\u672a\u5831\u544a", "\u5df2\u5831\u544a", "\u5f85\u5831\u544a", "\u5831\u544a\u4e2d", "\u5224\u8b80\u4e2d", "\u672a\u5224\u8b80", "\u5df2\u5224\u8b80", "\u672a\u5b8c\u6210", "\u5df2\u5b8c\u6210", "\u5b8c\u6210", // 未報告 已報告 待報告 報告中 判讀中 未判讀 已判讀 未完成 已完成 完成
        "\u5df2\u66ab\u5b58", "\u672a\u66ab\u5b58", "\u66ab\u5b58", "\u5df2\u5b58\u6a94", "\u5df2\u767c\u9001", "\u672a\u767c\u9001", "\u5df2\u7c3d\u6838", "\u672a\u7c3d\u6838", "\u5df2\u78ba\u8a8d", "\u672a\u78ba\u8a8d", // 已暫存 未暫存 暫存 已存檔 已發送 未發送 已簽核 未簽核 已確認 未確認
        "\u9396\u5b9a", "\u672a\u9396\u5b9a", "\u8349\u7a3f", "\u6b63\u5f0f", "\u672a\u958b\u59cb", "\u5df2\u6aa2\u67e5", "\u672a\u6aa2\u67e5", "\u662f", "\u5426", "\u6709", "\u7121" // 鎖定 未鎖定 草稿 正式 未開始 已檢查 未檢查 是 否 有 無
    };
    private static final String[] STATUS_ATTR_HINTS = new String[] {
        "status", "stat", "state", "flag", "lock", "temp", "save", "final", "complete", "finish",
        "sign", "confirm", "verify", "approve", "send", "draft"
    };
    private static final String[] STATUS_COLUMN_HINTS = new String[] {
        "\u72c0\u614b", "\u66ab\u5b58", "\u9396\u5b9a", "\u5b8c\u6210", "\u767c\u9001", "\u7c3d\u6838", "\u78ba\u8a8d" // 狀態 暫存 鎖定 完成 發送 簽核 確認
    };
    /** Row values that could name a person or an order; anything containing one is redacted. */
    private static final String[] IDENTITY_ATTRS = new String[] {
        "Patno", "Patname", "Patid", "Patbrithdate", "ReportnameVs", "Examoper",
        "Imageaccessno", "Accessno", "Oldaccessno"
    };

    // In memory only: tells whether two probes show the same case or text without naming either.
    private final List probeCases = new ArrayList();
    private final List probeTexts = new ArrayList();
    /** Random for each RIS start. The ordinals above mean nothing outside it. */
    private final String probeSession = generateToken(16);

    // Orders and operations this RIS session already attempted to stage. Never cleared.
    private final List stageAttempts = new ArrayList();
    private final List stageOps = new ArrayList();

    private static boolean isReadOnly() {
        return "true".equalsIgnoreCase(System.getProperty("risbridge.readOnly", "false"));
    }

    private static List capabilities() {
        List out = new ArrayList();
        out.add("raw_accession");
        out.add("probe_staging");
        if (!isReadOnly()) {
            out.add("insert_exact_order"); // insert_text checks "order" against the screen and the worklist row
            out.add("stage_full_draft"); // the whole text into a blank Exam; "stage_draft" was the comparison only
            out.add("stage_verified_editor"); // only into the editor the verified profile names
        }
        return out;
    }

    // ------------------------------------------------------------ probe_staging

    /**
     * Read-only structure of the staging-related controls: getters only, never a click, a
     * keystroke, a focus or a selection change. Labels are reported only when they consist of
     * known control words, statuses only as short codes, the report only as line shapes.
     */
    private void handleProbeStaging(Map req, Map result) {
        List comps = collectShowingComponents();
        CompRecord patComp = findFieldByPathOrLabel(comps, asString(req.get("patientPath")), PATIENT_LABELS);
        CompRecord accComp = findFieldByPathOrLabel(comps, asString(req.get("accessionPath")), ACCESSION_LABELS);
        String visiblePid = extractFieldValue(patComp, PATIENT_LABELS);
        String visibleAcc = extractFieldValue(accComp, ACCESSION_LABELS);
        List panels = showingReportMainPanels();
        Object row = panels.size() == 1 ? currentRow((Component) panels.get(0)) : null;

        List secrets = new ArrayList();
        addSecret(secrets, visiblePid);
        addSecret(secrets, visibleAcc);
        if (row != null) {
            for (int i = 0; i < IDENTITY_ATTRS.length; i++) {
                addSecret(secrets, readRowAttr(row, IDENTITY_ATTRS[i]));
            }
        }

        result.put("ok", Boolean.TRUE);
        result.put("agentVersion", new Integer(AGENT_VERSION));
        result.put("probeSchema", new Integer(PROBE_SCHEMA));
        result.put("probeSession", this.probeSession);
        result.put("windows", probeWindows());
        result.put("buttons", probeButtons(secrets));
        result.put("tables", probeTables(secrets));
        result.put("worklist", probeWorklist(row, panels.size(), visiblePid, visibleAcc, secrets));
        result.put("report", probeReport(findReportEditor(comps, asString(req.get("reportPath"))), secrets));
    }

    private List probeWindows() {
        List out = new ArrayList();
        List windows = showingWindows();
        for (int i = 0; i < windows.size(); i++) {
            WindowRecord wr = (WindowRecord) windows.get(i);
            Map m = new HashMap();
            m.put("path", wr.path);
            m.put("class", wr.window.getClass().getName());
            m.put("modal", Boolean.valueOf(wr.window instanceof Dialog && ((Dialog) wr.window).isModal()));
            m.put("active", Boolean.valueOf(wr.window.isActive()));
            out.add(m);
        }
        return out;
    }

    private List probeButtons(List secrets) {
        List out = new ArrayList();
        List buttons = collectButtons();
        for (int i = 0; i < buttons.size(); i++) {
            ButtonRecord br = (ButtonRecord) buttons.get(i);
            Map m = describeButton(br, secrets);
            m.put("enabled", Boolean.valueOf(br.button.isEnabled()));
            m.put("visible", Boolean.valueOf(br.button.isShowing()));
            m.put("menuItem", Boolean.valueOf(br.button instanceof JMenuItem));
            m.put("stageLabel", Boolean.valueOf(isStageButton(br.button)));
            out.add(m);
        }
        return out;
    }

    /** The identity of one button as the probe shows it and as a staging profile records it. */
    private static Map describeButton(ButtonRecord br, List secrets) {
        AbstractButton b = br.button;
        Map m = new HashMap();
        m.put("path", br.path);
        m.put("class", b.getClass().getName());
        m.put("text", safeLabel(b.getText(), secrets));
        m.put("tooltip", safeLabel(b.getToolTipText(), secrets));
        m.put("actionCommand", safeLabel(b.getActionCommand(), secrets));
        m.put("name", safeName(b.getName(), secrets));
        List listeners = new ArrayList();
        ActionListener[] al = b.getActionListeners();
        for (int i = 0; i < al.length; i++) {
            listeners.add(al[i].getClass().getName());
        }
        m.put("listeners", listeners);
        return m;
    }

    private List probeTables(List secrets) {
        List out = new ArrayList();
        List comps = collectShowingComponents();
        for (int i = 0; i < comps.size(); i++) {
            CompRecord cr = (CompRecord) comps.get(i);
            if (!(cr.comp instanceof JTable)) {
                continue;
            }
            JTable t = (JTable) cr.comp;
            int sel = t.getSelectedRow();
            List status = new ArrayList();
            for (int c = 0; c < t.getColumnCount(); c++) {
                String column = t.getColumnName(c) != null ? t.getColumnName(c).trim() : "";
                if (!containsAny(column, STATUS_COLUMN_HINTS) || column.length() > 12
                    || hasDigitRun(column, 4) || containsSecret(column, secrets)) {
                    continue;
                }
                Object val = sel >= 0 && sel < t.getRowCount() ? t.getValueAt(sel, c) : null;
                Map s = new HashMap();
                s.put("column", new Integer(c));
                s.put("name", column);
                s.put("value", safeStatus(val != null ? val.toString() : "", secrets));
                status.add(s);
            }
            Map m = new HashMap();
            m.put("path", cr.path);
            m.put("rows", new Integer(t.getRowCount()));
            m.put("cols", new Integer(t.getColumnCount()));
            m.put("selectedRow", new Integer(sel));
            m.put("status", status);
            out.add(m);
        }
        return out;
    }

    private Map probeWorklist(Object row, int panelCount, String visiblePid, String visibleAcc, List secrets) {
        Map m = new HashMap();
        m.put("panelCount", new Integer(panelCount));
        m.put("rowFound", Boolean.valueOf(row != null));
        if (row == null) {
            return m;
        }
        String patno = readRowAttr(row, "Patno");
        m.put("pidMatches", Boolean.valueOf(patno.length() > 0 && patno.equals(visiblePid)));
        m.put("rawAccessForm", accessionForm(readRowAttr(row, "Accessno"), visibleAcc));
        m.put("imageAccessForm", accessionForm(readRowAttr(row, "Imageaccessno"), visibleAcc));
        String examDate = normalizeDate(readRowAttr(row, "Examdatedt"));
        m.put("examDateValid", Boolean.valueOf(examDate.length() > 0));
        // 1, 2, 3... in the order first seen by a probe in this RIS session. Not an identifier.
        m.put("caseOrdinal", new Integer(ordinal(this.probeCases, patno + "|" + visibleAcc + "|" + examDate)));
        m.put("ordinalHasExamDate", Boolean.TRUE); // agents before v16 counted without the date

        List names = new ArrayList();
        List fields = new ArrayList();
        List all = rowAttributeNames(row);
        for (int i = 0; i < all.size(); i++) {
            String name = (String) all.get(i);
            if (!isIdentifier(name)) {
                continue;
            }
            names.add(name);
            if (!isStatusAttr(name)) {
                continue;
            }
            String value = readRowAttrStrict(row, name);
            Map f = new HashMap();
            f.put("name", name);
            f.put("present", Boolean.valueOf(value != null && value.length() > 0));
            f.put("value", isPersonOrDateAttr(name) ? "<excluded>" : safeStatus(value, secrets));
            fields.add(f);
        }
        m.put("attributeNames", names);
        m.put("statusFields", fields);
        return m;
    }

    private Map probeReport(CompRecord editor, List secrets) {
        Map m = new HashMap();
        boolean found = editor != null && editor.comp instanceof JTextComponent;
        m.put("found", Boolean.valueOf(found));
        if (!found) {
            return m;
        }
        JTextComponent tc = (JTextComponent) editor.comp;
        String text = normalizeNewlines(safeGetText(tc));
        m.put("path", editor.path);
        m.put("class", tc.getClass().getName());
        m.put("caption", safeLabel(findCaption(tc), secrets));
        m.put("editable", Boolean.valueOf(tc.isEditable()));
        m.put("enabled", Boolean.valueOf(tc.isEnabled()));
        m.put("length", new Integer(text.length()));
        m.put("blank", Boolean.valueOf(text.trim().length() == 0));
        m.put("textOrdinal", new Integer(ordinal(this.probeTexts, sha256(text))));

        String[] lines = text.split("\n", -1);
        List shapes = new ArrayList();
        boolean known = true;
        boolean comparison = false;
        for (int i = 0; i < lines.length; i++) {
            String kind = lineKind(lines[i], comparison);
            comparison = "comparison".equals(kind) || (comparison && "comparison_item".equals(kind));
            known = known && !"other".equals(kind) && !isAnswered(lines[i], kind);
            if (i < 60) {
                Map s = new HashMap();
                s.put("len", new Integer(lines[i].length()));
                s.put("blank", Boolean.valueOf("blank".equals(kind)));
                s.put("bullet", Boolean.valueOf(lines[i].trim().startsWith(">")));
                s.put("kind", kind);
                shapes.add(s);
            }
        }
        m.put("lineCount", new Integer(lines.length));
        m.put("lines", shapes);
        int[] markers = findMarkers(lines);
        m.put("marker1Line", new Integer(markers[0]));
        m.put("marker2Line", new Integer(markers[1]));
        m.put("markersUnique", Boolean.valueOf(markers[2] == 1));
        // Nothing but known, unanswered template lines. For diagnosis only: staging needs a blank Exam.
        m.put("pureTemplate", Boolean.valueOf(known && markers[2] == 1));
        return m;
    }

    private static int ordinal(List seen, String key) {
        int at = seen.indexOf(key);
        if (at < 0) {
            if (seen.size() >= 500) {
                return 0;
            }
            seen.add(key);
            at = seen.size() - 1;
        }
        return at + 1;
    }

    private static String accessionForm(String rowAcc, String visibleAcc) {
        if (rowAcc.length() == 0) {
            return "blank";
        }
        if (visibleAcc.length() == 0) {
            return "unknown";
        }
        if (rowAcc.equals(visibleAcc)) {
            return "same";
        }
        return rowAcc.equals(visibleAcc + PACS_SUFFIX) ? "pacs" : "other";
    }

    // ------------------------------------------------------------ redaction

    private static void addSecret(List secrets, String value) {
        String v = value != null ? value.trim() : "";
        if (v.length() >= 2) {
            secrets.add(v.toUpperCase());
        }
    }

    private static boolean containsSecret(String s, List secrets) {
        String upper = s.toUpperCase();
        for (int i = 0; i < secrets.size(); i++) {
            if (upper.indexOf((String) secrets.get(i)) >= 0) {
                return true;
            }
        }
        return false;
    }

    private static boolean containsAny(String s, String[] words) {
        for (int i = 0; i < words.length; i++) {
            if (s.indexOf(words[i]) >= 0) {
                return true;
            }
        }
        return false;
    }

    private static boolean hasDigitRun(String s, int length) {
        int run = 0;
        for (int i = 0; i < s.length(); i++) {
            run = Character.isDigit(s.charAt(i)) ? run + 1 : 0;
            if (run >= length) {
                return true;
            }
        }
        return false;
    }

    private static String shape(String s) {
        return "<len:" + s.length() + ">";
    }

    private static String safeLabel(String raw, List secrets) {
        if (raw == null) {
            return "";
        }
        String s = raw.replaceAll("<[^>]{0,80}>", " ").replaceAll("\\s+", " ").trim();
        if (s.length() == 0) {
            return "";
        }
        String rest = s.toUpperCase();
        for (int i = 0; i < LABEL_WORDS.length; i++) {
            rest = replaceAll(rest, LABEL_WORDS[i], " ");
        }
        rest = rest.replaceAll("(?:CTRL|ALT|SHIFT|F[0-9]{1,2})(?![A-Z0-9])", " ")
            .replaceAll("[(\uff08][A-Z][)\uff09]", " ") // （）
            .replaceAll("[\\s\\p{Punct}\uff08\uff09\u3001\uff0c\uff1a\u2026\u3000]+", ""); // （）、，：…　
        return s.length() <= 24 && rest.length() == 0 && !containsSecret(s, secrets) ? s : shape(s);
    }

    private static String safeName(String raw, List secrets) {
        String s = raw != null ? raw.trim() : "";
        if (s.length() == 0) {
            return "";
        }
        return isIdentifier(s) && !hasDigitRun(s, 4) && !containsSecret(s, secrets) ? s : shape(s);
    }

    private static boolean isIdentifier(String s) {
        return s.matches("[A-Za-z_][A-Za-z0-9_.$-]{0,60}");
    }

    private static String safeStatus(String raw, List secrets) {
        String s = raw != null ? raw.trim() : "";
        if (s.length() == 0) {
            return "";
        }
        for (int i = 0; i < STATUS_WORDS.length; i++) {
            if (STATUS_WORDS[i].equals(s)) {
                return s;
            }
        }
        return s.matches("[A-Za-z0-9_-]{1,5}") && !hasDigitRun(s, 4) && !containsSecret(s, secrets) ? s : shape(s);
    }

    private static boolean isStatusAttr(String name) {
        return containsAny(name.toLowerCase(), STATUS_ATTR_HINTS);
    }

    private static boolean isPersonOrDateAttr(String name) {
        String n = name.toLowerCase();
        return n.indexOf("name") >= 0 || n.indexOf("user") >= 0 || n.indexOf("oper") >= 0
            || n.indexOf("doctor") >= 0 || n.indexOf("date") >= 0 || n.indexOf("time") >= 0
            || n.indexOf("remark") >= 0 || n.indexOf("note") >= 0 || n.indexOf("desc") >= 0
            || n.endsWith("dt") || n.endsWith("dr") || n.endsWith("no") || n.endsWith("id")
            || n.endsWith("by") || n.endsWith("vs") || n.indexOf("person") >= 0 || n.indexOf("staff") >= 0
            || n.startsWith("emp") || n.indexOf("signer") >= 0;
    }

    // ------------------------------------------------------------ windows and buttons

    private static class WindowRecord {
        Window window;
        String path;
    }

    private static class ButtonRecord {
        AbstractButton button;
        String path;
        Window window;
    }

    /** Showing windows with the same path prefixes as collectShowingComponents. */
    private static List showingWindows() {
        List out = new ArrayList();
        Frame[] frames = Frame.getFrames();
        int frameIdx = 0;
        for (int i = 0; frames != null && i < frames.length; i++) {
            if (frames[i] != null && frames[i].isShowing()) {
                addWindow(frames[i], "F" + frameIdx, out);
                frameIdx++;
            }
        }
        return out;
    }

    private static void addWindow(Window w, String path, List out) {
        WindowRecord wr = new WindowRecord();
        wr.window = w;
        wr.path = path;
        out.add(wr);
        Window[] owned = w.getOwnedWindows();
        int subIdx = 0;
        for (int i = 0; owned != null && i < owned.length; i++) {
            if (owned[i] != null && owned[i].isShowing()) {
                addWindow(owned[i], path + "/W" + subIdx, out);
                subIdx++;
            }
        }
    }

    /** Any showing modal dialog, including one whose owner frame is hidden. */
    private static boolean modalDialogShowing() {
        Frame[] frames = Frame.getFrames();
        for (int i = 0; frames != null && i < frames.length; i++) {
            if (frames[i] != null && ownsModalDialog(frames[i])) {
                return true;
            }
        }
        return false;
    }

    private static boolean ownsModalDialog(Window w) {
        if (w instanceof Dialog && w.isShowing() && ((Dialog) w).isModal()) {
            return true;
        }
        Window[] owned = w.getOwnedWindows();
        for (int i = 0; owned != null && i < owned.length; i++) {
            if (owned[i] != null && ownsModalDialog(owned[i])) {
                return true;
            }
        }
        return false;
    }

    /** Buttons, toggles and menu items of every showing window, menus included without opening them. */
    private static List collectButtons() {
        List out = new ArrayList();
        List windows = showingWindows();
        for (int i = 0; i < windows.size(); i++) {
            WindowRecord wr = (WindowRecord) windows.get(i);
            collectButtonsIn(wr.window, wr.path, wr.window, out);
        }
        return out;
    }

    private static void collectButtonsIn(Container parent, String path, Window window, List out) {
        Map siblings = new HashMap();
        for (int i = 0; i < parent.getComponentCount(); i++) {
            Component c = parent.getComponent(i);
            if (c == null) {
                continue;
            }
            String cls = shortClassName(c.getClass().getName());
            if (!c.isShowing()) {
                // Paths index showing siblings only, so a hidden button gets no usable path.
                if (c instanceof AbstractButton) {
                    addButton((AbstractButton) c, path + "/" + cls + "[hidden]", window, out);
                }
                continue;
            }
            Integer prev = (Integer) siblings.get(cls);
            int idx = prev != null ? prev.intValue() + 1 : 0;
            siblings.put(cls, new Integer(idx));
            String at = path + "/" + cls + "[" + idx + "]";
            if (c instanceof AbstractButton) {
                addButton((AbstractButton) c, at, window, out);
            }
            if (c instanceof JMenu) {
                collectMenu((JMenu) c, at, window, out);
            } else if (c instanceof Container) {
                collectButtonsIn((Container) c, at, window, out);
            }
        }
    }

    private static void collectMenu(JMenu menu, String path, Window window, List out) {
        Component[] items = menu.getMenuComponents();
        for (int i = 0; i < items.length; i++) {
            if (!(items[i] instanceof JMenuItem)) {
                continue;
            }
            String at = path + "/" + shortClassName(items[i].getClass().getName()) + "[" + i + "]";
            addButton((JMenuItem) items[i], at, window, out);
            if (items[i] instanceof JMenu) {
                collectMenu((JMenu) items[i], at, window, out);
            }
        }
    }

    private static void addButton(AbstractButton b, String path, Window window, List out) {
        ButtonRecord br = new ButtonRecord();
        br.button = b;
        br.path = path;
        br.window = window;
        out.add(br);
    }

    /**
     * The same question about a real button, answered from what the RIS itself has there. The
     * identity the probe shows is shortened to "<len:N>" where it could name somebody, which
     * would also hide a forbidden word.
     */
    private static boolean isStageButton(AbstractButton b) {
        String text = b.getText();
        String tooltip = b.getToolTipText();
        if (plainLabel(text).indexOf(STAGE_WORD) < 0 && plainLabel(tooltip).indexOf(STAGE_WORD) < 0) {
            return false;
        }
        return !hidesForbidden(text, FORBIDDEN_LABEL) && !hidesForbidden(tooltip, FORBIDDEN_LABEL)
            && !hidesForbidden(b.getActionCommand(), FORBIDDEN_COMMAND)
            && !hidesForbidden(b.getName(), FORBIDDEN_COMMAND);
    }

    /** Without HTML tags and white space, which may split a word. */
    private static String plainLabel(String raw) {
        return raw != null ? raw.replaceAll("<[^>]*>", "").replaceAll("[\\s\u00a0\u3000]+", "") : "";
    }

    private static boolean hidesForbidden(String raw, String[] words) {
        return raw != null && (isForbidden(raw, words) || isForbidden(plainLabel(raw), words));
    }

    /** True for a label that says 暫存 and nothing that could be a formal save, send or sign-off. */
    private static boolean isStageButton(Map identity) {
        String text = asText(identity.get("text"));
        String tooltip = asText(identity.get("tooltip"));
        if (text.indexOf(STAGE_WORD) < 0 && tooltip.indexOf(STAGE_WORD) < 0) {
            return false;
        }
        return !isForbidden(text, FORBIDDEN_LABEL) && !isForbidden(tooltip, FORBIDDEN_LABEL)
            && !isForbidden(asText(identity.get("actionCommand")), FORBIDDEN_COMMAND)
            && !isForbidden(asText(identity.get("name")), FORBIDDEN_COMMAND);
    }

    private static boolean isForbidden(String label, String[] words) {
        String rest = replaceAll(replaceAll(label.toUpperCase(), STAGE_WORD + "\u6a94", " "), STAGE_WORD, " "); // 檔
        return containsAny(rest, words);
    }

    private static String asText(Object o) {
        return o instanceof String ? (String) o : "";
    }

    // ------------------------------------------------------------ report text

    private static String normLine(String raw) {
        String s = raw.trim();
        if (s.startsWith(">")) {
            s = s.substring(1).trim();
        }
        return s.toLowerCase().replaceAll("\\s+", " ");
    }

    private static String lineKind(String raw, boolean inComparison) {
        String s = normLine(raw);
        if (s.length() == 0) {
            return raw.trim().length() == 0 ? "blank" : "other";
        }
        if (s.equals(normLine(MARKER_1))) {
            return "marker1";
        }
        if (s.equals(normLine(MARKER_2))) {
            return "marker2";
        }
        if (LINE_COMPARISON.matcher(s).matches()) {
            return "comparison";
        }
        if (inComparison && LINE_COMPARISON_ITEM.matcher(s).matches()) {
            return "comparison_item";
        }
        if (LINE_OPENING.matcher(s).matches()) {
            return "opening";
        }
        if (LINE_TECHNIQUE.matcher(s).matches()) {
            return "technique";
        }
        return LINE_COMPOSITION.matcher(s).matches() ? "composition" : "other";
    }

    /** A comparison line that already states a result: one chosen reason, a full date or a grade. */
    private static boolean isAnswered(String raw, String kind) {
        String s = normLine(raw);
        if ("comparison".equals(kind)) {
            return s.matches(".*:\\s*no .*") && s.indexOf('/') < 0;
        }
        return "comparison_item".equals(kind) && (s.matches("20[0-9]{2}/[0-9]{1,2}/[0-9]{1,2}.*")
            || s.matches(".*category\\s*[0-6].*") || s.indexOf(GRADE_EXTERNAL) >= 0);
    }

    /** {first marker line, second marker line, 1 when both occur exactly once and adjacent}. */
    private static int[] findMarkers(String[] lines) {
        int first = -1;
        int second = -1;
        int count = 0;
        for (int i = 0; i < lines.length; i++) {
            String s = normLine(lines[i]);
            if (s.equals(normLine(MARKER_1))) {
                first = first < 0 ? i : first;
                count++;
            } else if (s.equals(normLine(MARKER_2))) {
                second = second < 0 ? i : second;
                count++;
            }
        }
        boolean paired = count == 2 && first >= 0
            && (second == first + 1 || (second == first + 2 && lines[first + 1].trim().length() == 0));
        return new int[] { first, second, paired ? 1 : 0 };
    }

    /** report_generator.exam_protocol: the entry of STAGE_PROTOCOLS for an order name. */
    private static int examProtocol(String orderName) {
        String name = orderName.replaceAll("^[\\s\u00a0\u3000]+|[\\s\u00a0\u3000]+$", "");
        if (name.indexOf(ORDER_SELF_PAID) >= 0) {
            return 0;
        }
        if (name.indexOf(ORDER_HIGH_RISK) >= 0) {
            return 1;
        }
        if (containsAny(name, ORDER_SCREENING)) {
            return 2;
        }
        return "mammography".equalsIgnoreCase(name) ? 3 : 4;
    }

    /** Exactly the checked comparison paragraph the assistant's draft may contain. */
    private static boolean isComparison(String text) {
        for (int i = 0; i < COMPARISON_NO.length; i++) {
            if (COMPARISON_NO[i].equals(text)) {
                return true;
            }
        }
        String[] lines = text.split("\n", -1);
        if (!COMPARISON_YES.equals(lines[0]) || lines.length < 2 || lines.length > 1 + MAX_COMPARISON_ROWS) {
            return false;
        }
        for (int i = 1; i < lines.length; i++) {
            if (!COMPARISON_ROW.matcher(lines[i]).matches()) {
                return false;
            }
        }
        return true;
    }

    /**
     * Exactly the text report_generator.staged_report builds: opening sentence, technique,
     * comparison, density C and the two marker lines, with the title and technique of this very
     * order name. Nothing else can be written.
     */
    private static boolean isStageReport(String text, String orderName) {
        String[] lines = text.split("\n", -1);
        int side = -1;
        String title = "";
        for (int i = 0; i < STAGE_SIDES.length; i++) {
            String tail = " of " + STAGE_SIDES[i] + STAGE_OPENING_TAIL;
            if (lines[0].endsWith(tail)) {
                side = i;
                title = lines[0].substring(0, lines[0].length() - tail.length());
            }
        }
        // Opening, blank line, at least one comparison line, density and the two markers.
        if (side < 0 || lines.length < 6 || lines[1].length() > 0) {
            return false;
        }
        int at = 2;
        String technique = "";
        if (lines[at].startsWith(STAGE_TECHNIQUE)) {
            technique = lines[at].substring(STAGE_TECHNIQUE.length());
            at++;
        }
        String[] protocol = STAGE_PROTOCOLS[examProtocol(orderName)];
        boolean known = protocol[0].equals(title) && protocol[1].equals(technique);
        int density = lines.length - 3;
        if (!known || at >= density || !lines[density].equals(side == 0 ? STAGE_DENSITY_BOTH : STAGE_DENSITY_ONE)
            || !lines[density + 1].equals(MARKER_1) || !lines[density + 2].equals(MARKER_2)) {
            return false;
        }
        StringBuffer comparison = new StringBuffer(lines[at]);
        for (int i = at + 1; i < density; i++) {
            comparison.append('\n').append(lines[i]);
        }
        return isComparison(comparison.toString());
    }

    /** The document's own characters, so offsets are exact; null when the view differs from it. */
    private static String documentText(JTextComponent tc) {
        try {
            Document doc = tc.getDocument();
            String text = doc.getText(0, doc.getLength());
            return text.indexOf('\r') < 0 && text.equals(normalizeNewlines(safeGetText(tc))) ? text : null;
        } catch (BadLocationException ex) {
            return null;
        }
    }

    private static void replaceRange(JTextComponent tc, int start, int end, String text) throws BadLocationException {
        if (tc instanceof JTextArea) {
            ((JTextArea) tc).replaceRange(text, start, end);
            return;
        }
        Document doc = tc.getDocument();
        doc.remove(start, end - start);
        doc.insertString(start, text, null);
    }

    private static String sha256(String text) {
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(text.getBytes("UTF-8"));
            return toHex(digest);
        } catch (Exception ex) {
            throw new IllegalStateException("SHA-256 unavailable");
        }
    }

    // ------------------------------------------------------------ worklist row

    private static List showingReportMainPanels() {
        List out = new ArrayList();
        List windows = showingWindows();
        for (int i = 0; i < windows.size(); i++) {
            collectReportMainPanels(((WindowRecord) windows.get(i)).window, out);
        }
        return out;
    }

    private static void collectReportMainPanels(Container parent, List out) {
        for (int i = 0; i < parent.getComponentCount(); i++) {
            Component c = parent.getComponent(i);
            if (c == null || !c.isShowing()) {
                continue;
            }
            if (isReportMainPanelClass(c)) {
                out.add(c);
            } else if (c instanceof Container) {
                collectReportMainPanels((Container) c, out);
            }
        }
    }

    private static Object currentRow(Component panel) {
        try {
            Object view = invokeNoArgMethod(panel, "getWorkListViewObject");
            return view != null ? invokeNoArgMethod(view, "getCurrentRow") : null;
        } catch (Exception ex) {
            return null;
        }
    }

    /** Like readRowAttr, but null when the attribute cannot be read at all. */
    private static String readRowAttrStrict(Object row, String attrName) {
        try {
            Method m = row.getClass().getMethod("getAttribute", new Class[] { String.class });
            if (!m.isAccessible()) {
                m.setAccessible(true);
            }
            Object val = m.invoke(row, new Object[] { attrName });
            return val != null ? val.toString().trim() : "";
        } catch (Exception ex) {
            return null;
        }
    }

    private static final Pattern DATE_YMD =
        Pattern.compile("([0-9]{4})[-./]([0-9]{1,2})[-./]([0-9]{1,2})(?:[T\\s].*)?");
    private static final Pattern DATE_COMPACT = Pattern.compile("([0-9]{4})([0-9]{2})([0-9]{2})");

    /** YYYY-MM-DD, or "" when the value is not a clear date. */
    private static String normalizeDate(String raw) {
        String s = raw != null ? raw.trim() : "";
        Matcher m = DATE_YMD.matcher(s);
        if (!m.matches()) {
            m = DATE_COMPACT.matcher(s);
            if (!m.matches()) {
                return "";
            }
        }
        int month = Integer.parseInt(m.group(2));
        int day = Integer.parseInt(m.group(3));
        if (month < 1 || month > 12 || day < 1 || day > 31) {
            return "";
        }
        return m.group(1) + (month < 10 ? "-0" : "-") + month + (day < 10 ? "-0" : "-") + day;
    }

    // ------------------------------------------------------------ stage_draft

    /** One staging operation. Fields below the line are set on the EDT. */
    private static class StageRun {
        String opId = "";
        String caseKey = "";
        long draftVersion;
        String pid;
        String acc;
        String rawAcc;
        String imageAcc;
        String exam;
        String orderName;
        String report;
        String patientPath;
        String accessionPath;
        String reportPath;
        Map profile;
        // ----
        Component panel;
        JTextComponent editor;
        AbstractButton button;
        Component focusOwner;
        Window activeWindow;
        String original;
        String expected;
        String statusBefore;
        volatile boolean written;
        volatile boolean rolledBack;
        volatile boolean clicked;
        volatile String reason = "";

        String orderKey() {
            return pid + "|" + acc + "|" + exam;
        }
    }

    /**
     * Stage one checked draft for one order: verify, fill the blank Exam, verify again after
     * the RIS has handled the edit, press the one verified 暫存 button, then watch the same row
     * for its staged status. Never a formal save, send or sign-off, and never a second try.
     * The write and the click are separate EDT tasks so that a focus or row change the RIS
     * makes in response to the edit is seen before the click.
     */
    private Map runStageDraft(Map req) {
        final StageRun run = new StageRun();
        String refused = readStageRequest(req, run);
        if (refused.length() > 0) {
            return stageReceipt(run, OUTCOME_NOT_EXECUTED, refused);
        }
        synchronized (this.stageOps) {
            if (this.stageOps.contains(run.opId)) {
                return stageReceipt(run, OUTCOME_AMBIGUOUS, "DUPLICATE_OP");
            }
            this.stageOps.add(run.opId);
            if (this.stageAttempts.contains(run.orderKey())) {
                return stageReceipt(run, OUTCOME_AMBIGUOUS, "ALREADY_ATTEMPTED");
            }
        }

        int status = runOnEdt(new Runnable() {
            public void run() {
                try {
                    run.reason = stageWrite(run);
                } catch (Throwable t) {
                    run.reason = "INTERNAL_ERROR";
                }
            }
        }, 2000L, 5000L);
        if (status == EDT_CANCELLED) {
            return stageReceipt(run, OUTCOME_NOT_EXECUTED, "EDT_TIMEOUT");
        }
        if (status != EDT_DONE) {
            return stageReceipt(run, OUTCOME_AMBIGUOUS, "EDT_OUTCOME_UNKNOWN");
        }
        if (run.reason.length() > 0) {
            return stageReceipt(run, stoppedOutcome(run), run.reason);
        }

        status = runOnEdt(new Runnable() {
            public void run() {
                try {
                    run.reason = stageClick(run);
                } catch (Throwable t) {
                    run.reason = "INTERNAL_ERROR";
                }
            }
        }, 2000L, 8000L);
        if (status != EDT_DONE) {
            return stageReceipt(run, OUTCOME_AMBIGUOUS,
                status == EDT_CANCELLED ? "EDT_TIMEOUT_AFTER_WRITE" : "EDT_OUTCOME_UNKNOWN");
        }
        if (run.reason.length() > 0) {
            return stageReceipt(run, stoppedOutcome(run), run.reason);
        }
        return watchReceipt(run);
    }

    /** Known not executed only when nothing was pressed and the editor is as it was. */
    private static String stoppedOutcome(StageRun run) {
        return !run.clicked && (!run.written || run.rolledBack) ? OUTCOME_NOT_EXECUTED : OUTCOME_AMBIGUOUS;
    }

    private static Map stageReceipt(StageRun run, String outcome, String reason) {
        Map m = new HashMap();
        m.put("ok", Boolean.valueOf(OUTCOME_STAGED.equals(outcome)));
        m.put("receipt", Boolean.TRUE);
        m.put("outcome", outcome);
        m.put("reason", reason);
        m.put("opId", run.opId);
        m.put("draftVersion", new Long(run.draftVersion));
        m.put("caseKey", run.caseKey);
        m.put("written", Boolean.valueOf(run.written));
        m.put("rolledBack", Boolean.valueOf(run.rolledBack));
        m.put("clicked", Boolean.valueOf(run.clicked));
        m.put("agentVersion", new Integer(AGENT_VERSION));
        return m;
    }

    private static String readStageRequest(Map req, StageRun run) {
        String op = asText(req.get("opId"));
        String key = asText(req.get("caseKey"));
        Object version = req.get("draftVersion");
        if (!op.matches("[0-9a-f]{32}") || !key.matches("[0-9a-f]{64}") || !(version instanceof Long)
            || ((Long) version).longValue() < 1L || !(req.get("target") instanceof Map)) {
            return "BAD_REQUEST";
        }
        run.opId = op;
        run.caseKey = key;
        run.draftVersion = ((Long) version).longValue();
        if (isReadOnly()) {
            return "READ_ONLY_MODE";
        }
        Map target = (Map) req.get("target");
        run.pid = asText(target.get("patientId"));
        run.acc = asText(target.get("accessionNo"));
        run.rawAcc = asText(target.get("rawAccessNo"));
        run.imageAcc = asText(target.get("imageAccessNo"));
        run.exam = asText(target.get("examDate"));
        if (run.pid.length() == 0 || run.acc.length() == 0 || !run.exam.equals(normalizeDate(run.exam))
            || run.exam.length() == 0 || (run.rawAcc.length() == 0 && run.imageAcc.length() == 0)) {
            return "TARGET_INCOMPLETE";
        }
        run.orderName = asText(req.get("orderName"));
        if (run.orderName.trim().length() == 0) {
            return "ORDER_NAME_REQUIRED";
        }
        run.report = asText(req.get("report"));
        if (!isStageReport(run.report, run.orderName)) {
            return "BAD_REPORT";
        }
        run.patientPath = asText(req.get("patientPath"));
        run.accessionPath = asText(req.get("accessionPath"));
        run.reportPath = asText(req.get("reportPath"));
        if (run.patientPath.length() == 0 || run.accessionPath.length() == 0 || run.reportPath.length() == 0) {
            return "SELECTORS_REQUIRED";
        }
        if (!(req.get("profile") instanceof Map)) {
            return "PROFILE_REQUIRED";
        }
        run.profile = (Map) req.get("profile");
        return checkProfile(run.profile);
    }

    private static String checkProfile(Map p) {
        Object schema = p.get("schema");
        if (!(schema instanceof Long) || ((Long) schema).longValue() != PROFILE_SCHEMA) {
            return "PROFILE_INVALID";
        }
        List checks = asList(p.get("checks"));
        if (!Boolean.TRUE.equals(p.get("verified"))) {
            return "PROFILE_NOT_VERIFIED";
        }
        for (int i = 0; i < PROFILE_CHECKS.length; i++) {
            if (!checks.contains(PROFILE_CHECKS[i])) {
                return "PROFILE_NOT_VERIFIED";
            }
        }
        if (!(p.get("button") instanceof Map)) {
            return "PROFILE_INVALID";
        }
        Map b = (Map) p.get("button");
        String[] keys = new String[] { "class", "path", "text", "tooltip", "actionCommand", "name" };
        for (int i = 0; i < keys.length; i++) {
            if (!isComparable(b.get(keys[i]), i < 2)) {
                return "PROFILE_INVALID";
            }
        }
        if (!(p.get("editor") instanceof Map)) {
            return "PROFILE_INVALID";
        }
        Map e = (Map) p.get("editor");
        if (!isComparable(e.get("path"), true) || !isComparable(e.get("class"), true)
            || !isComparable(e.get("caption"), false)) {
            return "PROFILE_INVALID";
        }
        if (asList(b.get("listeners")).isEmpty()) {
            return "PROFILE_INVALID";
        }
        if (!isStageButton(b)) {
            return "FORBIDDEN_BUTTON";
        }
        List stageable = asList(p.get("stageableStatuses"));
        List staged = asList(p.get("stagedStatuses"));
        if (!isIdentifier(asText(p.get("statusAttr"))) || stageable.isEmpty() || staged.isEmpty()) {
            return "PROFILE_INVALID";
        }
        for (int i = 0; i < stageable.size(); i++) {
            if (!(stageable.get(i) instanceof String) || asText(stageable.get(i)).startsWith("<")
                || staged.contains(stageable.get(i))) {
                return "PROFILE_INVALID";
            }
        }
        for (int i = 0; i < staged.size(); i++) {
            String s = asText(staged.get(i));
            if (s.length() == 0 || s.startsWith("<")) {
                return "PROFILE_INVALID";
            }
        }
        // Other status attributes (a lock flag, say) that must keep an accepted value.
        if (!(p.get("guardAttrs") instanceof Map)) {
            return "PROFILE_INVALID";
        }
        Iterator it = ((Map) p.get("guardAttrs")).entrySet().iterator();
        while (it.hasNext()) {
            Map.Entry guard = (Map.Entry) it.next();
            if (!isIdentifier(asText(guard.getKey())) || asList(guard.getValue()).isEmpty()) {
                return "PROFILE_INVALID";
            }
        }
        // No text but a blank Exam is acceptable, so a profile that lists templates is outdated.
        return p.containsKey("templateSha256") ? "PROFILE_INVALID" : "";
    }

    /** A profile text to compare with. "<len:5>" is what the probe shows instead of a value. */
    private static boolean isComparable(Object o, boolean required) {
        return o instanceof String && !((String) o).startsWith("<") && (!required || ((String) o).length() > 0);
    }

    private static List asList(Object o) {
        return o instanceof List ? (List) o : new ArrayList();
    }

    /** Screen and row must both name exactly this order: leading zeros and letter case kept. */
    private String verifyTarget(StageRun run, List comps) {
        List panels = showingReportMainPanels();
        if (panels.size() != 1) {
            return panels.isEmpty() ? "REPORT_PANEL_NOT_FOUND" : "REPORT_PANEL_NOT_UNIQUE";
        }
        Component panel = (Component) panels.get(0);
        if (run.panel != null && run.panel != panel) {
            return "TARGET_CHANGED";
        }
        CompRecord pat = findFieldByPathOrLabel(comps, run.patientPath, PATIENT_LABELS);
        CompRecord acc = findFieldByPathOrLabel(comps, run.accessionPath, ACCESSION_LABELS);
        String problem = orderProblem(panel, pat, acc, run.pid, run.acc, run.rawAcc, run.imageAcc, run.exam, false);
        if (problem.length() == 0) {
            run.panel = panel;
        }
        return problem;
    }

    /** The same check for insert_text, on the report panel that holds the editor. */
    private static String exactOrderProblem(Map order, Component editor, CompRecord pat, CompRecord acc) {
        String[] keys = new String[] { "patientId", "accessionNo", "examDate", "rawAccessNo", "imageAccessNo" };
        for (int i = 0; i < keys.length; i++) {
            if (!(order.get(keys[i]) instanceof String) || (i < 3 && asText(order.get(keys[i])).length() == 0)) {
                return "ORDER_INVALID";
            }
        }
        Component panel = editor;
        while (panel != null && !isReportMainPanelClass(panel)) {
            panel = panel.getParent();
        }
        if (panel == null) {
            return "REPORT_PANEL_NOT_FOUND";
        }
        return orderProblem(panel, pat, acc, asText(order.get(keys[0])), asText(order.get(keys[1])),
            asText(order.get(keys[3])), asText(order.get(keys[4])), asText(order.get(keys[2])), true);
    }

    /** `absentIsBlank`: a row without one of the two accession attributes counts as one that leaves it blank. */
    private static String orderProblem(Component panel, CompRecord pat, CompRecord acc, String wantPid,
                                       String wantAcc, String wantRaw, String wantImage, String wantExam,
                                       boolean absentIsBlank) {
        if (pat == null || acc == null || !SwingUtilities.isDescendingFrom(pat.comp, panel)
            || !SwingUtilities.isDescendingFrom(acc.comp, panel)) {
            return "TARGET_NOT_FOUND";
        }
        Object row = currentRow(panel);
        if (row == null) {
            return "ROW_NOT_FOUND";
        }
        if (!wantPid.equals(extractFieldValue(pat, PATIENT_LABELS))
            || !wantPid.equals(readRowAttrStrict(row, "Patno"))) {
            return "PATIENT_MISMATCH";
        }
        String raw = readRowAttrStrict(row, "Accessno");
        String image = readRowAttrStrict(row, "Imageaccessno");
        if (absentIsBlank) {
            raw = raw != null ? raw : "";
            image = image != null ? image : "";
        }
        if (!wantAcc.equals(extractFieldValue(acc, ACCESSION_LABELS)) || !wantRaw.equals(raw)
            || !wantImage.equals(image) || !namesOrder(raw, wantAcc) || !namesOrder(image, wantAcc)) {
            return "ACCESSION_MISMATCH";
        }
        if (!wantExam.equals(normalizeDate(readRowAttrStrict(row, "Examdatedt")))) {
            return "EXAM_DATE_MISMATCH";
        }
        return "";
    }

    private static boolean namesOrder(String rowAcc, String acc) {
        return rowAcc.length() == 0 || rowAcc.equals(acc) || rowAcc.equals(acc + PACS_SUFFIX);
    }

    /** The report wording came from this name: still the only one shown for the current row. */
    private static boolean orderNameHolds(StageRun run) {
        List names = orderNames(run.panel, currentRow(run.panel));
        return names.size() == 1 && run.orderName.equals(names.get(0));
    }

    private static String readStatus(StageRun run) {
        Object row = currentRow(run.panel);
        return row != null ? readRowAttrStrict(row, asText(run.profile.get("statusAttr"))) : null;
    }

    private static boolean guardsHold(StageRun run) {
        Object row = currentRow(run.panel);
        Iterator it = ((Map) run.profile.get("guardAttrs")).entrySet().iterator();
        while (it.hasNext()) {
            Map.Entry e = (Map.Entry) it.next();
            String value = row != null ? readRowAttrStrict(row, (String) e.getKey()) : null;
            if (value == null || !asList(e.getValue()).contains(value)) {
                return false;
            }
        }
        return true;
    }

    /** The editor the hospital test wrote to, by place, class and, when it has one, caption. */
    private static boolean editorHolds(StageRun run, CompRecord rep) {
        Map want = (Map) run.profile.get("editor");
        String caption = asText(want.get("caption"));
        return rep.path.equals(want.get("path")) && rep.comp.getClass().getName().equals(want.get("class"))
            && (caption.length() == 0 || caption.equals(safeLabel(findCaption(rep.comp), new ArrayList())));
    }

    /** First EDT task: verify everything, then fill the blank Exam. "" when written. */
    private String stageWrite(StageRun run) throws BadLocationException {
        if (modalDialogShowing()) {
            return "DIALOG_OPEN";
        }
        List comps = collectShowingComponents();
        String problem = verifyTarget(run, comps);
        if (problem.length() > 0) {
            return problem;
        }
        if (!orderNameHolds(run)) {
            return "ORDER_NAME_MISMATCH";
        }
        run.statusBefore = readStatus(run);
        if (run.statusBefore == null) {
            return "STATUS_UNREADABLE";
        }
        if (!asList(run.profile.get("stageableStatuses")).contains(run.statusBefore) || !guardsHold(run)) {
            return "STATUS_NOT_STAGEABLE";
        }

        CompRecord rep = findReportEditor(comps, run.reportPath);
        if (rep == null || !isMultilineTextComponent(rep.comp) || !SwingUtilities.isDescendingFrom(rep.comp, run.panel)) {
            return "REPORT_EDITOR_NOT_FOUND";
        }
        if (!editorHolds(run, rep)) {
            return "EDITOR_MISMATCH";
        }
        run.editor = (JTextComponent) rep.comp;
        if (!run.editor.isEnabled() || !run.editor.isEditable()) {
            return "REPORT_EDITOR_NOT_EDITABLE";
        }
        run.original = documentText(run.editor);
        if (run.original == null) {
            return "REPORT_EDITOR_UNSUPPORTED";
        }
        if (run.original.trim().length() > 0) {
            return "EXISTING_TEXT"; // an unedited template too: never write over anything
        }
        problem = findStageButton(run);
        if (problem.length() > 0) {
            return problem;
        }
        KeyboardFocusManager kfm = KeyboardFocusManager.getCurrentKeyboardFocusManager();
        run.focusOwner = kfm.getFocusOwner();
        run.activeWindow = kfm.getActiveWindow();

        run.expected = run.report;
        run.written = true; // from here on, stopping is no longer "nothing happened"
        replaceRange(run.editor, 0, run.original.length(), run.report);
        return "";
    }

    /** Second EDT task: nothing but our own text may have changed; then press 暫存 once. */
    private String stageClick(StageRun run) throws BadLocationException {
        if (modalDialogShowing()) {
            return "DIALOG_OPEN";
        }
        List comps = collectShowingComponents();
        CompRecord rep = findReportEditor(comps, run.reportPath);
        if (verifyTarget(run, comps).length() > 0 || rep == null || rep.comp != run.editor) {
            return "TARGET_CHANGED"; // another order may be open: touch nothing
        }
        if (!run.expected.equals(documentText(run.editor))) {
            return "TEXT_CHANGED";
        }
        if (!run.statusBefore.equals(readStatus(run)) || !guardsHold(run)) {
            return "STATUS_CHANGED";
        }
        AbstractButton before = run.button;
        KeyboardFocusManager kfm = KeyboardFocusManager.getCurrentKeyboardFocusManager();
        String problem = findStageButton(run);
        if (problem.length() == 0 && run.button != before) {
            problem = "BUTTON_CHANGED";
        }
        if (problem.length() == 0
            && (kfm.getFocusOwner() != run.focusOwner || kfm.getActiveWindow() != run.activeWindow)) {
            problem = "FOCUS_CHANGED";
        }
        if (problem.length() == 0 && !orderNameHolds(run)) {
            problem = "ORDER_NAME_MISMATCH";
        }
        if (problem.length() == 0 && !editorHolds(run, rep)) {
            problem = "EDITOR_MISMATCH";
        }
        if (problem.length() > 0) {
            // Same order, our own unsaved text: put the editor back as it was.
            replaceRange(run.editor, 0, run.expected.length(), run.original);
            run.rolledBack = run.original.equals(documentText(run.editor));
            return problem;
        }
        synchronized (this.stageOps) {
            this.stageAttempts.add(run.orderKey());
        }
        run.clicked = true;
        run.button.doClick();
        return "";
    }

    /**
     * The one showing, enabled button with exactly the profile's identity and place. Like the
     * probe, it wants a single 暫存 button in the report window, whatever is behind another one.
     */
    private static String findStageButton(StageRun run) {
        Map want = (Map) run.profile.get("button");
        Window window = SwingUtilities.getWindowAncestor(run.editor);
        List buttons = collectButtons();
        ButtonRecord hit = null;
        int candidates = 0;
        for (int i = 0; i < buttons.size(); i++) {
            ButtonRecord br = (ButtonRecord) buttons.get(i);
            if (br.button instanceof JMenuItem || !br.button.isShowing() || br.window != window) {
                continue;
            }
            if (!isStageButton(br.button)) {
                continue;
            }
            candidates++;
            if (sameButton(want, describeButton(br, new ArrayList()))) {
                hit = br;
            }
        }
        if (candidates > 1) {
            return "BUTTON_NOT_UNIQUE";
        }
        if (hit == null) {
            return "BUTTON_NOT_FOUND";
        }
        if (!hit.path.equals(want.get("path")) || !sameTabs(hit.button, run.editor)) {
            return "BUTTON_MOVED";
        }
        if (!hit.button.isEnabled()) {
            return "BUTTON_DISABLED";
        }
        run.button = hit.button;
        return "";
    }

    private static boolean sameButton(Map want, Map have) {
        String[] keys = new String[] { "class", "text", "tooltip", "actionCommand", "name", "listeners" };
        for (int i = 0; i < keys.length; i++) {
            if (!have.get(keys[i]).equals(want.get(keys[i]))) {
                return false;
            }
        }
        return true;
    }

    /** Every tab the button sits in must also hold the editor. */
    private static boolean sameTabs(Component button, Component editor) {
        Component child = button;
        for (Container p = button.getParent(); p != null; p = p.getParent()) {
            if (p instanceof JTabbedPane && !SwingUtilities.isDescendingFrom(editor, child)) {
                return false;
            }
            child = p;
        }
        return true;
    }

    /**
     * After the click, only look. Staged means the very same order, still open with our text,
     * shows a staged status on two readings in a row. Anything else is left for a person.
     */
    private Map watchReceipt(final StageRun run) {
        long deadline = System.currentTimeMillis() + RECEIPT_WAIT_MS;
        int hits = 0;
        while (true) {
            final String[] seen = new String[] { "" };
            int status = runOnEdt(new Runnable() {
                public void run() {
                    try {
                        seen[0] = receiptState(run);
                    } catch (Throwable t) {
                        seen[0] = "INTERNAL_ERROR";
                    }
                }
            }, 2000L, 2000L);
            if (status != EDT_DONE) {
                return stageReceipt(run, OUTCOME_AMBIGUOUS, "EDT_TIMEOUT_AFTER_CLICK");
            }
            if (OUTCOME_STAGED.equals(seen[0])) {
                hits++;
                if (hits >= 2) {
                    return stageReceipt(run, OUTCOME_STAGED, "");
                }
            } else if (seen[0].length() > 0) {
                return stageReceipt(run, OUTCOME_AMBIGUOUS, seen[0]);
            } else {
                hits = 0;
                if (System.currentTimeMillis() >= deadline) {
                    return stageReceipt(run, OUTCOME_AMBIGUOUS, "NO_RECEIPT");
                }
            }
            try {
                Thread.sleep(RECEIPT_POLL_MS);
            } catch (InterruptedException ie) {
                return stageReceipt(run, OUTCOME_AMBIGUOUS, "INTERRUPTED");
            }
        }
    }

    /** "staged", "" while still waiting, or why the result cannot be told. */
    private String receiptState(StageRun run) {
        if (modalDialogShowing()) {
            return "DIALOG_OPEN";
        }
        List comps = collectShowingComponents();
        CompRecord rep = findReportEditor(comps, run.reportPath);
        if (verifyTarget(run, comps).length() > 0 || rep == null || rep.comp != run.editor) {
            return "ROW_MOVED";
        }
        if (!run.expected.equals(documentText(run.editor))) {
            return "TEXT_CHANGED";
        }
        String status = readStatus(run);
        if (status == null) {
            return "STATUS_UNREADABLE";
        }
        if (asList(run.profile.get("stagedStatuses")).contains(status)) {
            return OUTCOME_STAGED;
        }
        return run.statusBefore.equals(status) ? "" : "STATUS_UNEXPECTED";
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
        return toHex(buf);
    }

    private static String toHex(byte[] buf) {
        StringBuffer sb = new StringBuffer(buf.length * 2);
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
