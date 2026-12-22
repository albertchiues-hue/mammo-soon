package com.oratech.ris.client;

import java.awt.BorderLayout;
import javax.swing.JPanel;

/**
 * TEST ONLY. Stands in for the hospital client's report panel so RisBridgeAgent finds the same
 * class name, nesting and accessor as in the real RIS. Never packaged into RisBridgeAgent.jar.
 */
public class ReportMainPanel extends JPanel {

    public static class PatientBasicPanel extends JPanel {
    }

    public static class ReportPanel extends JPanel {
    }

    private final Object workList;

    public ReportMainPanel(Object workList) {
        super(new BorderLayout());
        this.workList = workList;
    }

    public Object getWorkListViewObject() {
        return this.workList;
    }
}
