#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import sys
import json
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from typing import List, Dict, Tuple, Optional
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# --- Optional secure storage for credentials ---
try:
    import keyring  # pip install keyring
except Exception:
    keyring = None

APP_NAME = "ConfluencePDFExporter"
CONFIG_PATH = os.path.join(os.path.expanduser("~"), f".{APP_NAME}_config.json")
KEYRING_SERVICE = APP_NAME

# ---------------- Networking helpers ----------------

def new_session() -> requests.Session:
    s = requests.Session()
    retries = Retry(
        total=8,
        backoff_factor=0.7,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST", "HEAD", "OPTIONS"])
    )
    ad = HTTPAdapter(max_retries=retries)
    s.mount("https://", ad)
    s.mount("http://", ad)
    return s

def sanitize_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]', "_", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name[:120]

# ---------------- Confluence API ----------------

def parse_parent_id(parent_input: str) -> str:
    """
    Accepts a full Confluence URL or a numeric ID.
    Returns the numeric page ID as a string.
    """
    parent_input = parent_input.strip()
    if parent_input.isdigit():
        return parent_input
    # Try to extract ID from common Cloud URL forms
    # e.g. .../wiki/spaces/SPACE/pages/46172493/Page-Title
    m = re.search(r"/pages/(\d+)", parent_input)
    if m:
        return m.group(1)
    # Some older links use ?pageId=ID
    m = re.search(r"[?&]pageId=(\d+)", parent_input)
    if m:
        return m.group(1)
    raise ValueError("Could not extract pageId from the provided Parent Page URL/ID.")

def get_page(sess: requests.Session, base_url: str, auth: Tuple[str, str], page_id: str) -> Dict:
    url = urljoin(base_url, f"/wiki/rest/api/content/{page_id}")
    r = sess.get(url, auth=auth, timeout=60, params={"expand": "title"})
    if r.status_code == 404:
        raise RuntimeError(f"Page {page_id} not found or no permission.")
    r.raise_for_status()
    return r.json()

def get_direct_children(sess: requests.Session, base_url: str, auth: Tuple[str, str], parent_id: str, limit: int = 0) -> List[Dict]:
    out: List[Dict] = []
    start = 0
    page_size = 200
    while True:
        url = urljoin(base_url, f"/wiki/rest/api/content/{parent_id}/child/page")
        params = {"limit": page_size, "start": start, "expand": "title"}
        r = sess.get(url, params=params, auth=auth, timeout=60)
        if r.status_code == 429:
            time.sleep(int(r.headers.get("Retry-After", "3")))
            continue
        r.raise_for_status()
        data = r.json()
        for it in data.get("results", []):
            out.append({"id": it["id"], "title": it.get("title", f"page-{it['id']}")})
        if not data.get("_links", {}).get("next"):
            break
        start += page_size
        if limit and len(out) >= limit:
            out = out[:limit]
            break
    if limit and len(out) > limit:
        out = out[:limit]
    return out

def export_pdf_native(sess: requests.Session, base_url: str, auth: Tuple[str, str], page_id: str) -> bytes:
    """
    Classic PDF export endpoint (works when PDF export is enabled and allowed):
      /wiki/spaces/flyingpdf/pdfpageexport.action?pageId={id}
    """
    url = urljoin(base_url, "/wiki/spaces/flyingpdf/pdfpageexport.action")
    r = sess.get(url, params={"pageId": page_id}, auth=auth, timeout=300)
    if r.status_code == 429:
        time.sleep(int(r.headers.get("Retry-After", "5")))
        r = sess.get(url, params={"pageId": page_id}, auth=auth, timeout=300)
    r.raise_for_status()
    ctype = r.headers.get("Content-Type", "")
    if "pdf" not in ctype.lower():
        raise RuntimeError(f"Export for pageId={page_id} did not return PDF (Content-Type={ctype}).")
    return r.content

def export_pdf_fallback(sess: requests.Session, base_url: str, auth: Tuple[str, str], page_id: str) -> bytes:
    """
    Fallback: fetch HTML 'export_view' and render to PDF via pdfkit/wkhtmltopdf.
    """
    try:
        import pdfkit  # optional dependency
    except Exception as e:
        raise RuntimeError("Fallback requires 'pdfkit'. Install with: pip install pdfkit") from e

    # Get HTML export view
    info_url = urljoin(base_url, f"/wiki/rest/api/content/{page_id}")
    r = sess.get(info_url, auth=auth, timeout=60, params={"expand": "body.export_view,title"})
    r.raise_for_status()
    data = r.json()
    title = data.get("title", f"page-{page_id}")
    html = data.get("body", {}).get("export_view", {}).get("value", "")
    if not html:
        raise RuntimeError(f"No export_view HTML available for pageId={page_id}")

    full_html = f"""<!doctype html>
<html><head>
<meta charset="utf-8"><title>{title}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
</head><body>{html}</body></html>"""

    # Try default config; let user set wkhtmltopdf on PATH.
    try:
        return pdfkit.from_string(full_html, False)  # returns PDF bytes
    except OSError:
        # Windows common path hint:
        wkhtml = r"C:\Program Files\wkhtmltopdf\bin\wkhtmltopdf.exe"
        if os.path.exists(wkhtml):
            config = pdfkit.configuration(wkhtmltopdf=wkhtml)
            return pdfkit.from_string(full_html, False, configuration=config)
        raise

# ---------------- Config & Credentials ----------------

def load_config() -> dict:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "base_url": "https://cargo-partner.atlassian.net/wiki",
        "parent_input": "",
        "include_parent": True,
        "limit": 10,
        "out_dir": os.path.join(os.path.expanduser("~"), "Confluence_PDFs"),
        "prefix_date": False,
        "digits": 2,
        "use_fallback": False,
        "saved_email": ""
    }

def save_config(cfg: dict):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception as e:
        messagebox.showwarning("Warning", f"Could not save config file:\n{e}")

def save_credentials(email: str, token: str):
    if keyring is None:
        raise RuntimeError("keyring is not available. Install with: pip install keyring")
    keyring.set_password(KEYRING_SERVICE, "email", email or "")
    keyring.set_password(KEYRING_SERVICE, "token", token or "")

def load_credentials() -> Tuple[str, str]:
    if keyring is None:
        return ("", "")
    email = keyring.get_password(KEYRING_SERVICE, "email") or ""
    token = keyring.get_password(KEYRING_SERVICE, "token") or ""
    return (email, token)

# ---------------- UI App ----------------

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Confluence PDF Exporter")
        self.geometry("720x540")
        self.resizable(True, True)

        self.cfg = load_config()
        self.sess = new_session()

        self._build_ui()
        self._load_from_config()

    def _build_ui(self):
        pad = {"padx": 8, "pady": 6}

        frm = ttk.Frame(self)
        frm.pack(fill="both", expand=True, padx=10, pady=10)

        # Base URL
        ttk.Label(frm, text="Base URL").grid(row=0, column=0, sticky="w")
        self.var_base = tk.StringVar()
        ttk.Entry(frm, textvariable=self.var_base, width=60).grid(row=0, column=1, columnspan=3, sticky="we", **pad)

        # Email
        ttk.Label(frm, text="Email").grid(row=1, column=0, sticky="w")
        self.var_email = tk.StringVar()
        ttk.Entry(frm, textvariable=self.var_email, width=40).grid(row=1, column=1, sticky="we", **pad)

        # Token (password field)
        ttk.Label(frm, text="API Token").grid(row=1, column=2, sticky="w")
        self.var_token = tk.StringVar()
        ttk.Entry(frm, textvariable=self.var_token, show="*", width=40).grid(row=1, column=3, sticky="we", **pad)

        # Save / Load credentials
        creds_bar = ttk.Frame(frm)
        creds_bar.grid(row=2, column=1, columnspan=3, sticky="w")
        ttk.Button(creds_bar, text="Save Credentials", command=self.on_save_creds).pack(side="left", padx=4)
        ttk.Button(creds_bar, text="Load Credentials", command=self.on_load_creds).pack(side="left", padx=4)
        ttk.Button(creds_bar, text="Verify Connection", command=self.on_verify).pack(side="left", padx=12)

        # Parent URL / ID
        ttk.Label(frm, text="Parent Page URL or ID").grid(row=3, column=0, sticky="w")
        self.var_parent = tk.StringVar()
        ttk.Entry(frm, textvariable=self.var_parent, width=60).grid(row=3, column=1, columnspan=3, sticky="we", **pad)

        # Options
        self.var_include_parent = tk.BooleanVar(value=True)
        ttk.Checkbutton(frm, text="Include parent as 00_", variable=self.var_include_parent).grid(row=4, column=1, sticky="w")
        self.var_prefix_date = tk.BooleanVar(value=False)
        ttk.Checkbutton(frm, text="Prefix date (YYYY-MM-DD__)", variable=self.var_prefix_date).grid(row=4, column=2, sticky="w")

        self.var_use_fallback = tk.BooleanVar(value=False)
        ttk.Checkbutton(frm, text="Use HTML→PDF fallback (pdfkit + wkhtmltopdf)", variable=self.var_use_fallback).grid(row=4, column=3, sticky="w")

        # Limit and digits
        ttk.Label(frm, text="Max PDFs (0 = all children)").grid(row=5, column=0, sticky="w")
        self.var_limit = tk.IntVar(value=10)
        ttk.Spinbox(frm, from_=0, to=5000, textvariable=self.var_limit, width=10).grid(row=5, column=1, sticky="w")

        ttk.Label(frm, text="Digits (zero padding)").grid(row=5, column=2, sticky="e")
        self.var_digits = tk.IntVar(value=2)
        ttk.Spinbox(frm, from_=2, to=6, textvariable=self.var_digits, width=10).grid(row=5, column=3, sticky="w")

        # Output folder
        ttk.Label(frm, text="Output folder").grid(row=6, column=0, sticky="w")
        self.var_out = tk.StringVar()
        out_entry = ttk.Entry(frm, textvariable=self.var_out, width=60)
        out_entry.grid(row=6, column=1, columnspan=2, sticky="we", **pad)
        ttk.Button(frm, text="Browse…", command=self.on_browse).grid(row=6, column=3, sticky="w")

        # Buttons
        btn_bar = ttk.Frame(frm)
        btn_bar.grid(row=7, column=0, columnspan=4, sticky="we", pady=(12,0))
        ttk.Button(btn_bar, text="Export PDFs", command=self.on_export).pack(side="right", padx=6)
        ttk.Button(btn_bar, text="Save Settings", command=self.on_save_settings).pack(side="right", padx=6)

        # Log area
        ttk.Label(frm, text="Log").grid(row=8, column=0, sticky="nw")
        self.txt = tk.Text(frm, height=14, wrap="word")
        self.txt.grid(row=8, column=1, columnspan=3, sticky="nsew")
        frm.rowconfigure(8, weight=1)
        frm.columnconfigure(3, weight=1)

    def log(self, s: str):
        self.txt.insert("end", s + "\n")
        self.txt.see("end")
        self.update_idletasks()

    def _load_from_config(self):
        cfg = self.cfg
        self.var_base.set(cfg.get("base_url", ""))
        self.var_parent.set(cfg.get("parent_input", ""))
        self.var_include_parent.set(bool(cfg.get("include_parent", True)))
        self.var_limit.set(int(cfg.get("limit", 10)))
        self.var_out.set(cfg.get("out_dir", os.path.join(os.path.expanduser("~"), "Confluence_PDFs")))
        self.var_prefix_date.set(bool(cfg.get("prefix_date", False)))
        self.var_digits.set(int(cfg.get("digits", 2)))
        self.var_use_fallback.set(bool(cfg.get("use_fallback", False)))
        self.var_email.set(cfg.get("saved_email", ""))

        # Try to load secrets from keyring
        if keyring is not None:
            email, token = load_credentials()
            if email and not self.var_email.get():
                self.var_email.set(email)
            if token:
                self.var_token.set(token)

    def on_browse(self):
        path = filedialog.askdirectory()
        if path:
            self.var_out.set(path)

    def on_save_settings(self):
        self.cfg.update({
            "base_url": self.var_base.get().strip(),
            "parent_input": self.var_parent.get().strip(),
            "include_parent": bool(self.var_include_parent.get()),
            "limit": int(self.var_limit.get()),
            "out_dir": self.var_out.get().strip(),
            "prefix_date": bool(self.var_prefix_date.get()),
            "digits": int(self.var_digits.get()),
            "use_fallback": bool(self.var_use_fallback.get()),
            "saved_email": self.var_email.get().strip(),
        })
        save_config(self.cfg)
        messagebox.showinfo("Saved", "Settings saved.")

    def on_save_creds(self):
        if keyring is None:
            messagebox.showerror("Error", "keyring is not installed. Run: pip install keyring")
            return
        email = self.var_email.get().strip()
        token = self.var_token.get().strip()
        if not email or not token:
            messagebox.showwarning("Missing", "Email and API Token are required to save.")
            return
        try:
            save_credentials(email, token)
            messagebox.showinfo("Saved", "Credentials saved to system keyring.")
        except Exception as e:
            messagebox.showerror("Error", f"Could not save credentials:\n{e}")

    def on_load_creds(self):
        if keyring is None:
            messagebox.showerror("Error", "keyring is not installed.")
            return
        try:
            email, token = load_credentials()
            self.var_email.set(email or "")
            self.var_token.set(token or "")
            messagebox.showinfo("Loaded", "Credentials loaded from keyring.")
        except Exception as e:
            messagebox.showerror("Error", f"Could not load credentials:\n{e}")

    def on_verify(self):
        base = self.var_base.get().strip()
        email = self.var_email.get().strip()
        token = self.var_token.get().strip()
        parent_input = self.var_parent.get().strip()

        if not base or not email or not token:
            messagebox.showwarning("Missing", "Base URL, Email, and API Token are required.")
            return
        try:
            pid = parse_parent_id(parent_input) if parent_input else None
        except Exception as e:
            pid = None
            self.log(f"[Verify] Parent parse warning: {e}")

        auth = (email, token)
        try:
            # Verify token works
            self.log("[Verify] Checking current user…")
            r = self.sess.get(urljoin(base, "/wiki/rest/api/user/current"), auth=auth, timeout=30)
            if r.status_code != 200:
                raise RuntimeError(f"Auth failed: HTTP {r.status_code}: {r.text[:200]}")
            self.log("[Verify] ✅ Token valid.")

            # If parent provided, check view permission
            if pid:
                self.log(f"[Verify] Checking access to parent page {pid}…")
                p = get_page(self.sess, base, auth, pid)
                self.log(f"[Verify] ✅ Can view: “{p.get('title','(no title)')}” (id {pid})")

                # Quick native PDF export probe (may be forbidden if export disabled)
                try:
                    self.log("[Verify] Probing native PDF export…")
                    # HEAD often not supported; do GET with small timeout and ignore body on success
                    pr = self.sess.get(urljoin(base, "/wiki/spaces/flyingpdf/pdfpageexport.action"),
                                       params={"pageId": pid}, auth=auth, timeout=30)
                    if pr.status_code == 200 and "pdf" in (pr.headers.get("Content-Type","").lower()):
                        self.log("[Verify] ✅ Native PDF export appears enabled.")
                    elif pr.status_code == 403:
                        self.log("[Verify] ⚠️ Native PDF export forbidden (403). Use fallback or ask admin for permission.")
                    else:
                        self.log(f"[Verify] ⚠️ Native PDF export uncertain (HTTP {pr.status_code}).")
                except Exception as e:
                    self.log(f"[Verify] ⚠️ Native PDF probe error: {e}")

            messagebox.showinfo("Verification", "Verification finished. See log for details.")
        except Exception as e:
            messagebox.showerror("Verification failed", str(e))

    def on_export(self):
        base = self.var_base.get().strip()
        email = self.var_email.get().strip()
        token = self.var_token.get().strip()
        parent_input = self.var_parent.get().strip()
        include_parent = bool(self.var_include_parent.get())
        limit = int(self.var_limit.get())
        out_dir = self.var_out.get().strip()
        prefix_date = bool(self.var_prefix_date.get())
        digits = max(2, int(self.var_digits.get()))
        use_fallback = bool(self.var_use_fallback.get())

        if not base or not email or not token or not parent_input:
            messagebox.showwarning("Missing", "Please fill Base URL, Email, API Token, and Parent Page URL/ID.")
            return

        try:
            pid = parse_parent_id(parent_input)
        except Exception as e:
            messagebox.showerror("Parent error", str(e))
            return

        os.makedirs(out_dir, exist_ok=True)
        auth = (email, token)

        # Build list (parent optional + children)
        pages: List[Dict] = []
        try:
            if include_parent:
                parent = get_page(self.sess, base, auth, pid)
                pages.append({"id": parent["id"], "title": parent.get("title", f"page-{parent['id']}")})
            children = get_direct_children(self.sess, base, auth, pid, limit=limit)
            pages.extend(children)
        except Exception as e:
            messagebox.showerror("Load error", f"Could not load pages:\n{e}")
            return

        if not pages:
            self.log("No pages to export.")
            return

        # Numbering width
        needed = max(digits, len(str(len(pages))))
        digits = max(2, needed)

        from datetime import date
        date_prefix = f"{date.today().isoformat()}__" if prefix_date else ""

        self.log(f"Exporting {len(pages)} page(s) to {out_dir} …")
        ok, fail = 0, 0
        for idx, p in enumerate(pages):
            order_str = str(idx).zfill(digits)
            title = p.get("title", f"page-{p['id']}")
            fname = f"{order_str}_{sanitize_filename(title)}.pdf"
            path = os.path.join(out_dir, f"{date_prefix}{fname}")
            try:
                if use_fallback:
                    try:
                        blob = export_pdf_native(self.sess, base, auth, p["id"])
                    except requests.HTTPError as e:
                        if e.response is not None and e.response.status_code == 403:
                            # forbidden → try fallback
                            blob = export_pdf_fallback(self.sess, base, auth, p["id"])
                        else:
                            raise
                else:
                    blob = export_pdf_native(self.sess, base, auth, p["id"])

                with open(path, "wb") as f:
                    f.write(blob)
                ok += 1
                self.log(f"[{order_str}] OK  {title}")
            except Exception as e:
                fail += 1
                self.log(f"[{order_str}] FAIL {title} ({p['id']}): {e}")

        self.log(f"\nDone. Success: {ok}, Failed: {fail}")
        if fail == 0:
            messagebox.showinfo("Completed", f"Export finished. {ok} file(s) saved.")
        else:
            messagebox.showwarning("Completed with errors", f"Export finished. {ok} OK, {fail} failed. See log.")

def main():
    app = App()
    app.mainloop()

if __name__ == "__main__":
    main()
