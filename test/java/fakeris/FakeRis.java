package fakeris;

import com.oratech.ris.client.ReportMainPanel;
import java.awt.AWTEvent;
import java.awt.BorderLayout;
import java.awt.Dimension;
import java.awt.Toolkit;
import java.awt.event.AWTEventListener;
import java.awt.event.ActionEvent;
import java.awt.event.ActionListener;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.Map;
import javax.swing.BorderFactory;
import javax.swing.JButton;
import javax.swing.JDialog;
import javax.swing.JFrame;
import javax.swing.JLabel;
import javax.swing.JMenu;
import javax.swing.JMenuBar;
import javax.swing.JMenuItem;
import javax.swing.JPanel;
import javax.swing.JScrollPane;
import javax.swing.JSplitPane;
import javax.swing.JTabbedPane;
import javax.swing.JTable;
import javax.swing.JTextArea;
import javax.swing.JTextField;
import javax.swing.SwingUtilities;
import javax.swing.Timer;
import javax.swing.event.CaretEvent;
import javax.swing.event.CaretListener;
import javax.swing.event.DocumentEvent;
import javax.swing.event.DocumentListener;
import javax.swing.table.DefaultTableModel;
import risbridge.RisBridgeAgent;

/**
 * TEST ONLY. A small Swing RIS with fictional orders that runs the real RisBridgeAgent. It is laid
 * out so the shipped ris_selectors.json paths resolve. Driven over stdin, one command per line:
 *
 *   reset TAB key=value TAB ...   load a fresh order and choose how the RIS reacts
 *   state                         report the text, status and what was pressed or touched
 *
 * Never packaged into RisBridgeAgent.jar.
 */
public class FakeRis {

    /** Like a BC4J row: attributes by name, and an unknown name throws. */
    public static class Row {
        final Map<String, String> values = new LinkedHashMap<String, String>();

        public Object getAttribute(String name) {
            if (!values.containsKey(name)) {
                throw new IllegalArgumentException("no attribute " + name);
            }
            return values.get(name);
        }

        public String[] getAttributeNames() {
            return values.keySet().toArray(new String[0]);
        }
    }

    public static class WorkList {
        Row current;

        public Object getCurrentRow() {
            return current;
        }
    }

    private static final WorkList LIST = new WorkList();
    private static final Map<String, String> OPTIONS = new HashMap<String, String>();
    private static final PohaiTextField[] FIELDS = new PohaiTextField[4];
    private static final PohaiUndoableTextArea EDITOR = new PohaiUndoableTextArea();
    private static final JPanel TOOLBAR = new JPanel();
    private static final DefaultTableModel ORDERS = new DefaultTableModel(new Object[] { "醫令清單" }, 0);
    private static JPanel editorHolder;
    private static JFrame frame;
    private static PohaiButton stage;
    private static PohaiButton twin;
    private static JDialog dialog;
    private static boolean armed = false;
    private static int stageClicks = 0;
    private static int formalClicks = 0;
    private static int inputEvents = 0;
    private static int focusEvents = 0;
    private static int caretEvents = 0;
    private static int edits = 0;

    public static void main(String[] args) throws Exception {
        final PrintStream out = new PrintStream(System.out, true, "UTF-8");
        SwingUtilities.invokeAndWait(new Runnable() {
            public void run() {
                build();
            }
        });
        new RisBridgeAgent();
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in, "UTF-8"));
        out.println("READY");
        String line;
        while ((line = in.readLine()) != null) {
            final String[] parts = line.split("\t", -1);
            final String[] reply = new String[] { "OK" };
            SwingUtilities.invokeAndWait(new Runnable() {
                public void run() {
                    if ("reset".equals(parts[0])) {
                        reset(parts);
                    } else if ("state".equals(parts[0])) {
                        reply[0] = state();
                    }
                }
            });
            out.println(reply[0]);
        }
        System.exit(0);
    }

    private static PohaiButton button(String text, final Runnable action) {
        PohaiButton b = new PohaiButton(text);
        b.addActionListener(new ActionListener() {
            public void actionPerformed(ActionEvent e) {
                action.run();
            }
        });
        return b;
    }

    private static final Runnable FORMAL = new Runnable() {
        public void run() {
            formalClicks++;
        }
    };
    private static final Runnable STAGE = new Runnable() {
        public void run() {
            stageClicks++;
            onStage();
        }
    };

    private static void build() {
        ReportMainPanel main = new ReportMainPanel(LIST);
        ReportMainPanel.PatientBasicPanel patient = new ReportMainPanel.PatientBasicPanel();
        for (int i = 0; i < FIELDS.length; i++) {
            FIELDS[i] = new PohaiTextField();
            FIELDS[i].setEditable(false);
            patient.add(FIELDS[i]);
        }
        JSplitPane inner = new JSplitPane(JSplitPane.HORIZONTAL_SPLIT, new JScrollPane(EDITOR), new JLabel("Impression"));
        editorHolder = new JPanel(new BorderLayout());
        editorHolder.add(inner);
        ReportMainPanel.ReportPanel report = new ReportMainPanel.ReportPanel();
        report.setLayout(new BorderLayout());
        report.add(editorHolder);
        JTable history = new JTable(new Object[][] { { "2024/01/02", "已完成" }, { "2023/01/02", "已完成" } },
            new Object[] { "檢查日期", "報告狀態" });
        history.setRowSelectionInterval(0, 0);
        JSplitPane middle = new JSplitPane(JSplitPane.HORIZONTAL_SPLIT, report, new JScrollPane(history));
        middle.setResizeWeight(0.7);
        JPanel body = new JPanel(new BorderLayout());
        body.add(middle);
        JPanel lower = new JPanel(new BorderLayout());
        lower.add(body);
        lower.add(TOOLBAR, BorderLayout.SOUTH);
        JScrollPane orders = new JScrollPane(new JTable(ORDERS));
        orders.setPreferredSize(new Dimension(200, 60));
        lower.add(orders, BorderLayout.NORTH);
        main.add(new JSplitPane(JSplitPane.VERTICAL_SPLIT, patient, lower));

        CloseAndMaxTabbedPane tabs = new CloseAndMaxTabbedPane();
        tabs.addTab("報告", main);
        tabs.addTab("清單", new JPanel());
        JPanel content = new JPanel(new BorderLayout());
        content.add(tabs);

        JMenu menu = new JMenu("報告");
        menu.add(new JMenuItem("暫存"));
        menu.add(new JMenuItem("存檔"));
        JMenuBar bar = new JMenuBar();
        bar.add(menu);

        frame = new JFrame("合成測試病人甲 0012345");
        frame.setJMenuBar(bar);
        JPanel root = new JPanel(new BorderLayout());
        root.add(content);
        frame.setContentPane(root);
        frame.setSize(1000, 700);
        frame.setVisible(true);

        EDITOR.addCaretListener(new CaretListener() {
            public void caretUpdate(CaretEvent e) {
                caretEvents++;
            }
        });
        EDITOR.getDocument().addDocumentListener(new DocumentListener() {
            public void insertUpdate(DocumentEvent e) {
                onEdit();
            }

            public void removeUpdate(DocumentEvent e) {
                onEdit();
            }

            public void changedUpdate(DocumentEvent e) {
            }
        });
        Toolkit.getDefaultToolkit().addAWTEventListener(new AWTEventListener() {
            public void eventDispatched(AWTEvent e) {
                if ((e.getID() >= 1004 && e.getID() <= 1005)) {
                    focusEvents++;
                } else {
                    inputEvents++;
                }
            }
        }, AWTEvent.KEY_EVENT_MASK | AWTEvent.MOUSE_EVENT_MASK | AWTEvent.FOCUS_EVENT_MASK);
        reset(new String[] { "reset" });
    }

    private static String opt(String key, String fallback) {
        return OPTIONS.containsKey(key) ? OPTIONS.get(key) : fallback;
    }

    private static void reset(String[] parts) {
        armed = false;
        if (dialog != null) {
            dialog.dispose();
            dialog = null;
        }
        OPTIONS.clear();
        for (int i = 1; i < parts.length; i++) {
            int eq = parts[i].indexOf('=');
            OPTIONS.put(parts[i].substring(0, eq), parts[i].substring(eq + 1).replace("\\n", "\n"));
        }
        TOOLBAR.removeAll();
        stage = stageButton();
        stage.setEnabled(!"0".equals(opt("stageEnabled", "1")));
        if (!"0".equals(opt("stageButton", "1"))) {
            TOOLBAR.add(stage);
        }
        if ("1".equals(opt("twin", "0"))) {
            twin = stageButton();
            twin.setActionCommand(opt("twinCommand", twin.getActionCommand()));
            TOOLBAR.add(twin);
        }
        TOOLBAR.add(button("存檔(F2)", FORMAL));
        TOOLBAR.add(button("存檔發送(F3)", FORMAL));
        TOOLBAR.add(button("合成測試病人甲", FORMAL));
        PohaiButton hidden = button("簽核", FORMAL);
        hidden.setVisible(false);
        TOOLBAR.add(hidden);
        TOOLBAR.revalidate();
        frame.validate();

        load(opt("pid", "0012345"), opt("acc", "Mg-0001"), opt("raw", opt("acc", "Mg-0001")),
            opt("image", opt("acc", "Mg-0001") + "001"), opt("exam", "2026-12-19"), opt("status", "N"), opt("text", ""));
        listOrders(opt("orders", "自費乳房攝影"));
        if (OPTIONS.containsKey("orderAttr")) {
            LIST.current.values.put("Ordername", opt("orderAttr", ""));
        }
        if (OPTIONS.containsKey("rowPid")) {
            LIST.current.values.put("Patno", opt("rowPid", ""));
        }
        if ("1".equals(opt("noRow", "0"))) {
            LIST.current = null;
        }
        editorHolder.setBorder(BorderFactory.createTitledBorder(opt("caption", "Exam")));
        EDITOR.setEditable(!"0".equals(opt("editable", "1")));
        stageClicks = formalClicks = inputEvents = focusEvents = caretEvents = edits = 0;
        armed = true;
    }

    private static PohaiButton stageButton() {
        PohaiButton b = button(opt("stageText", "暫存"), STAGE);
        b.setActionCommand(opt("stageCommand", "tempSave"));
        b.setName(opt("stageName", "btnTempSave"));
        b.setToolTipText(OPTIONS.get("stageTooltip"));
        return b;
    }

    private static void load(String pid, String acc, String raw, String image, String exam, String status, String text) {
        Row row = new Row();
        row.values.put("Patno", pid);
        row.values.put("Patname", "合成測試病人甲");
        row.values.put("Patid", "A100000001");
        row.values.put("Patbrithdate", "1970-01-01");
        row.values.put("Accessno", raw);
        row.values.put("Imageaccessno", image);
        row.values.put("Oldaccessno", "");
        row.values.put("Ordergroup", "MG");
        row.values.put("Ordercode", "TESTMG01");
        row.values.put("Examdatedt", exam + " 08:30:00.0");
        row.values.put("ReportnameVs", "合成醫師");
        row.values.put("Examoper", "T0001");
        row.values.put("Remark", "合成備註");
        row.values.put("Reportstatus", status);
        row.values.put("Lockflag", "0");
        row.values.put("Tempsavename", "合成醫師");
        row.values.put("Statustext", "合成測試病人甲 已暫存");
        LIST.current = row;
        FIELDS[0].setText("合成測試病人甲");
        FIELDS[1].setText(acc);
        FIELDS[2].setText(pid);
        FIELDS[3].setText("1970-01-01");
        EDITOR.setText(text);
        frame.validate();
    }

    /** The order list of the open order; several names are separated by "|". */
    private static void listOrders(String names) {
        ORDERS.setRowCount(0);
        String[] all = names.split("\\|");
        for (int i = 0; i < all.length; i++) {
            ORDERS.addRow(new Object[] { all[i] });
        }
    }

    private static void nextOrder() {
        load("0099999", "Mg-9999", "Mg-9999", "Mg-9999001", "2026-12-19", "N", "");
    }

    private static void setStatus(String value) {
        LIST.current.values.put("Reportstatus", value);
    }

    private static void openDialog() {
        dialog = new JDialog(frame, "合成提示", true);
        dialog.getContentPane().add(new JLabel("合成測試病人甲"));
        dialog.setSize(200, 100);
        dialog.setVisible(true);
    }

    private static void onStage() {
        String how = opt("onStage", "normal");
        if ("normal".equals(how)) {
            setStatus("T");
        } else if ("async".equals(how)) {
            Timer t = new Timer(900, new ActionListener() {
                public void actionPerformed(ActionEvent e) {
                    setStatus("T");
                }
            });
            t.setRepeats(false);
            t.start();
        } else if ("jump".equals(how)) {
            setStatus("T");
            nextOrder();
        } else if ("odd".equals(how)) {
            setStatus("X");
        } else if ("clear".equals(how)) {
            setStatus("T");
            EDITOR.setText("");
        } else if ("throw".equals(how)) {
            throw new IllegalStateException("合成測試病人甲");
        } else if ("dialog".equals(how)) {
            SwingUtilities.invokeLater(new Runnable() {
                public void run() {
                    openDialog();
                }
            });
        } else if ("block".equals(how)) {
            Timer t = new Timer(11500, new ActionListener() {
                public void actionPerformed(ActionEvent e) {
                    dialog.dispose();
                }
            });
            t.setRepeats(false);
            t.start();
            openDialog();
        }
    }

    /** What this RIS does in response to the agent's first edit, once the edit is over. */
    private static void onEdit() {
        edits++;
        final String how = opt("onEdit", "");
        if (!armed || how.length() == 0) {
            return;
        }
        armed = false;
        if ("focus".equals(how)) {
            EDITOR.requestFocus();
            return;
        }
        SwingUtilities.invokeLater(new Runnable() {
            public void run() {
                if ("jump".equals(how)) {
                    nextOrder();
                } else if ("type".equals(how)) {
                    EDITOR.append("typed");
                } else if ("disable".equals(how)) {
                    stage.setEnabled(false);
                } else if ("status".equals(how)) {
                    setStatus("L");
                } else if ("order".equals(how)) {
                    listOrders("高風險乳房攝影");
                } else if ("dialog".equals(how)) {
                    openDialog();
                } else if ("twin".equals(how)) {
                    twin = stageButton();
                    twin.setActionCommand("other");
                    TOOLBAR.add(twin);
                    frame.validate();
                } else if ("caption".equals(how)) {
                    editorHolder.setBorder(BorderFactory.createTitledBorder("History"));
                } else if ("rebuild".equals(how)) {
                    TOOLBAR.remove(stage);
                    stage = stageButton();
                    TOOLBAR.add(stage, 0);
                    frame.validate();
                }
            }
        });
    }

    private static String state() {
        Row row = LIST.current;
        return "text=" + EDITOR.getText().replace("\n", "\\n")
            + "\tpid=" + FIELDS[2].getText()
            + "\tstatus=" + (row != null ? row.values.get("Reportstatus") : "")
            + "\tstageClicks=" + stageClicks + "\tformalClicks=" + formalClicks
            + "\tinputEvents=" + inputEvents + "\tfocusEvents=" + focusEvents
            + "\tcaretEvents=" + caretEvents + "\tedits=" + edits;
    }
}

class PohaiTextField extends JTextField {
    PohaiTextField() {
        super(12);
    }
}

class PohaiUndoableTextArea extends JTextArea {
}

class PohaiButton extends JButton {
    PohaiButton(String text) {
        super(text);
    }
}

class CloseAndMaxTabbedPane extends JTabbedPane {
}
