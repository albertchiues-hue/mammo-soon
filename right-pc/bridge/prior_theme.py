"""Mammo Soon light palette for the standalone Tk app, without importing Qt."""
from tkinter import ttk
from tkinter.font import Font

FONT = "Microsoft JhengHei UI"
BASE = "#FFFFFF"
PAGE = "#F1F5F9"
CARD = "#F8FAFC"
LINE = "#CBD5E1"
INK = "#0F172A"
MUTED = "#475569"
BLUE = "#0284C7"
DEEP = "#0369A1"
SOFT = "#E0F2FE"
GREEN = "#06685F"
AMBER = "#92430B"
DONE = dict(foreground=GREEN, background="#ECFDF5")
WARN = dict(foreground=AMBER, background="#FFFBEB")
TEXT = dict(background=CARD, foreground=INK, relief="flat", borderwidth=0,
            highlightthickness=1, highlightbackground=LINE, highlightcolor=BLUE,
            selectbackground=DEEP, selectforeground=BASE, padx=5, pady=3)


def install(root):
    root.configure(background=PAGE)
    root.option_add("*Font", "{Microsoft JhengHei UI} 10")
    style = ttk.Style(root)
    style.theme_use("clam")
    normal = (FONT, 10)
    bold = (FONT, 10, "bold")
    style.configure(".", background=BASE, foreground=INK, font=normal,
                    bordercolor=LINE, lightcolor=BASE, darkcolor=BASE, focuscolor=BLUE)
    style.configure("Page.TFrame", background=PAGE)
    style.configure("Card.TFrame", relief="solid", borderwidth=1)
    style.configure("Hint.TLabel", foreground=MUTED)
    style.configure("Title.TLabel", font=(FONT, 14, "bold"))
    style.configure("Count.TLabel", background=SOFT, foreground=DEEP, font=bold, padding=(8, 3))
    style.configure("TLabelframe.Label", font=bold, foreground=DEEP)
    style.configure("TSeparator", background=LINE)
    for name, bg, fg, hover, pressed in (
        ("TButton", BASE, INK, PAGE, LINE),
        ("Primary.TButton", BLUE, BASE, DEEP, "#075985"),
        ("Import.TButton", SOFT, DEEP, "#BAE6FD", "#7DD3FC"),
        ("Delete.TButton", BASE, "#B91C1C", "#FEF2F2", "#FEE2E2"),
    ):
        style.configure(name, background=bg, foreground=fg, padding=(9, 4),
                        font=bold if bg != BASE else normal, relief="flat",
                        bordercolor=LINE if bg == BASE else bg, lightcolor=bg,
                        darkcolor=bg, focuscolor=fg)
        style.map(name, foreground=[("disabled", "#64748B")],
                  background=[("disabled", PAGE), ("pressed", pressed), ("active", hover)],
                  bordercolor=[("disabled", LINE), ("focus", BLUE), ("active", pressed)])
    for name in ("TEntry", "TCombobox"):
        style.configure(name, padding=4, fieldbackground=BASE, arrowsize=12)
        style.map(name, fieldbackground=[("disabled", PAGE), ("readonly", BASE)],
                  bordercolor=[("focus", BLUE), ("active", BLUE)])
    height = max(28, Font(root=root, font=normal).metrics("linespace") + 7)
    style.configure("Treeview", rowheight=height, fieldbackground=BASE)
    style.map("Treeview", background=[("selected", DEEP)], foreground=[("selected", BASE)])
    style.configure("Treeview.Heading", background=PAGE, foreground=MUTED, font=bold,
                    padding=(2, 4), relief="flat")
    style.map("Treeview.Heading", background=[("active", SOFT)])
    style.configure("TScrollbar", background=LINE, troughcolor=CARD, arrowsize=13)
