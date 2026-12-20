#!/usr/bin/env python3
"""BBC Explorer app: one window that finds (or starts) a BBC node, runs the read-only
explorer on top of it and opens it in your browser.

    python app.py                 # window
    python app.py --no-gui        # console only
    BBC-Explorer.exe              # after build-exe.bat

Node choice, in order:
  1. A node already answering on 127.0.0.1:8645 (your miner node) or :8647 (our own): use it.
  2. Your usual setup, if a node.toml is found (C:\\BBC, ~\\bbc, or a folder under Desktop,
     Downloads or Documents holding node.toml + bbc-node.exe): start THAT node with your own
     config (so the BBC Miner app can use it). It keeps running when you close this window.
  3. Otherwise a private read-only node (ports 18647/8647, writes off) in our own data
     folder. It stops when you close this window.
A missing bbc-node binary is downloaded from the project's GitHub release and checked
against a pinned SHA-256 before it is ever run.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

import explorer as ex

APP_DIR_NAME = "BBCExplorer"
RELEASE_TAG = "v0.1.0-beta.1"
RELEASE_BASE = f"https://github.com/cannergtfo-commits/blazar-bot-chain/releases/download/{RELEASE_TAG}/"
# (release asset name, pinned SHA-256 from the project README, local file name).
# To move to a newer release, change RELEASE_TAG and these hashes (from the release's SHA256SUMS).
ASSETS = {
    "win32": ("bbc-node-windows-x86_64.exe", "72bd567d3e4391b5ab3c68583cc054b081bf6526bb76fc6682c19aff039b93c0", "bbc-node.exe"),
    "linux": ("bbc-node-linux-x86_64-musl-cpu", "9c5ca363e330ef0540b13454c76c8a3fe9705f67341b153ccbdd4910a9c5d792", "bbc-node"),
}
MINER_NODE_URL = "http://127.0.0.1:8645"     # where the BBC Miner app expects a node
PRIVATE_RPC, PRIVATE_P2P = 8647, 18647
IS_WIN = sys.platform == "win32"


def data_root():
    base = os.environ.get("LOCALAPPDATA") if IS_WIN else None
    base = base or os.path.join(os.path.expanduser("~"), ".local", "share")
    p = os.path.join(base, APP_DIR_NAME)
    os.makedirs(p, exist_ok=True)
    return p


def probe(url, timeout=2.0):
    """Return bbc_chainInfo if a BBC node answers at url, else None."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "bbc_chainInfo", "params": {}}).encode()
    req = urllib.request.Request(url.rstrip("/") + "/rpc", body, {"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            res = json.loads(r.read()).get("result")
        return res if isinstance(res, dict) and "genesis_id" in res else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_toml_value(text, key, default=None):
    m = re.search(rf"(?m)^\s*{re.escape(key)}\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|(\S+))", text)
    if not m:
        return default
    return next(g for g in m.groups() if g is not None)


def find_user_node_dir(explicit=None):
    """Find the folder holding the user's own node.toml (quickstart suggests C:\\BBC or ~/bbc)."""
    home = os.path.expanduser("~")
    direct = [explicit] if explicit else []
    direct += [os.path.join(home, "bbc"), os.path.join(home, "BBC"), os.getcwd(),
               os.path.dirname(os.path.abspath(sys.argv[0]))]
    if IS_WIN:
        direct += ["C:\\BBC", "C:\\bbc"]
    for d in direct:
        if d and os.path.isfile(os.path.join(d, "node.toml")):
            return d
    if explicit:
        return explicit  # caller reports a clear error if it has no node.toml
    for parent in (os.path.join(home, x) for x in ("Desktop", "Downloads", "Documents", "")):
        try:
            for e in list(os.scandir(parent))[:300]:
                if e.is_dir(follow_symlinks=False) and not e.name.startswith("."):
                    if os.path.isfile(os.path.join(e.path, "node.toml")) and \
                            os.path.isfile(os.path.join(e.path, "bbc-node.exe" if IS_WIN else "bbc-node")):
                        return e.path
        except OSError:
            pass
    return None


class Controller:
    """Does the work on a background thread and publishes simple status for the GUI/console."""

    def __init__(self, args):
        self.args = args
        self.lock = threading.Lock()
        self.s = {"node": "Starting…", "node_state": "work", "explorer": "", "sync": None,
                  "url": None, "error": None, "ready": False, "download": None}
        self.proc = None
        self.stop_node_on_exit = False
        self.srv = self.ix = self.api = None
        self.quitting = False

    def set(self, **kw):
        with self.lock:
            self.s.update(kw)

    def get(self):
        with self.lock:
            return dict(self.s)

    # ---------------------------------------------------------------- node discovery / start
    def find_binary(self, dirs):
        name = ASSETS.get("win32" if IS_WIN else "linux", (None, None, "bbc-node"))[2]
        for d in dirs:
            for cand in (name, "bbc-node.exe", "bbc-node"):
                p = os.path.join(d, cand)
                if os.path.isfile(p):
                    return p
        return None

    def download_node(self):
        key = "win32" if IS_WIN else "linux"
        if key not in ASSETS:
            raise RuntimeError("No bbc-node download is available for this OS; use --node-binary.")
        asset, want, local = ASSETS[key]
        bindir = os.path.join(data_root(), "bin")
        os.makedirs(bindir, exist_ok=True)
        dest, part = os.path.join(bindir, local), os.path.join(bindir, local + ".part")
        if os.path.isfile(dest) and sha256_file(dest) == want:
            return dest
        self.set(node="Downloading the BBC node (checked against a pinned SHA-256)…", download=0)
        req = urllib.request.Request(RELEASE_BASE + asset, headers={"User-Agent": "bbc-explorer"})
        h = hashlib.sha256()
        with urllib.request.urlopen(req, timeout=30) as r, open(part, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            got = 0
            while True:
                chunk = r.read(1 << 17)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
                if total:
                    self.set(download=got / total)
        if h.hexdigest() != want:
            os.remove(part)
            raise RuntimeError("Downloaded node did not match the pinned SHA-256; it was deleted and not run.")
        os.replace(part, dest)
        if not IS_WIN:
            os.chmod(dest, 0o755)
        self.set(download=None)
        return dest

    def spawn(self, binary, cwd, config, detach):
        log = open(os.path.join(cwd, "node-stdout.log"), "ab")
        kw = {}
        if IS_WIN:
            flags = 0x08000000  # CREATE_NO_WINDOW
            if detach:
                flags |= 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            kw["creationflags"] = flags
        elif detach:
            kw["start_new_session"] = True
        return subprocess.Popen([binary, "--config", config], cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, **kw)

    def ensure_node(self):
        a = self.args
        candidates = [a.node] if a.node else [MINER_NODE_URL, f"http://127.0.0.1:{PRIVATE_RPC}"]
        for url in candidates:
            info = probe(url)
            if info:
                self.set(node=f"Using the node already running at {url.replace('http://', '')}",
                         node_state="ok")
                return url, info
        if a.node:
            raise RuntimeError(f"No BBC node answered at {a.node}.")

        user_dir = find_user_node_dir(a.node_dir)
        user_cfg = os.path.join(user_dir, "node.toml") if user_dir else None
        if a.node_dir and not os.path.isfile(user_cfg):
            raise RuntimeError(f"No node.toml in {a.node_dir}")
        extra = [d for d in (user_dir, os.path.dirname(os.path.abspath(sys.argv[0])),
                             os.path.join(data_root(), "bin")) if d]
        if a.node_binary:
            binary = a.node_binary
        else:
            binary = self.find_binary(extra) or self.download_node()

        if user_cfg and os.path.isfile(user_cfg):
            txt = open(user_cfg, encoding="utf-8", errors="replace").read()
            bind = read_toml_value(txt, "rpc_bind", "127.0.0.1:8645")
            url = "http://" + bind
            self.set(node="Starting your node from " + user_dir + "…")
            self.proc = self.spawn(binary, user_dir, user_cfg, detach=True)  # keeps running after we quit
            self.stop_node_on_exit = False
        else:
            ndir = os.path.join(data_root(), "node")
            os.makedirs(ndir, exist_ok=True)
            cfg = os.path.join(ndir, "node.toml")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write('network = "mainnet"\n'
                        f"data_dir = '{os.path.join(ndir, 'data')}'\n"
                        f'p2p_bind = "0.0.0.0:{PRIVATE_P2P}"\n'
                        f'rpc_bind = "127.0.0.1:{PRIVATE_RPC}"\n'
                        "rpc_allow_writes = false\n\n[log]\nfile = \"node.log\"\n")
            url = f"http://127.0.0.1:{PRIVATE_RPC}"
            self.set(node="Starting a private read-only node…")
            self.proc = self.spawn(binary, ndir, cfg, detach=False)
            self.stop_node_on_exit = True

        deadline = time.time() + 120
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("The node exited right after starting. See node-stdout.log in its folder.")
            info = probe(url)
            if info:
                self.set(node_state="ok", node=("Your node" if not self.stop_node_on_exit else "Private read-only node")
                         + f" is running at {url.replace('http://', '')}")
                return url, info
            time.sleep(1)
        raise RuntimeError("The node did not start answering within two minutes.")

    # ---------------------------------------------------------------- main worker
    def run(self):
        try:
            url, info = self.ensure_node()
            db = os.path.join(data_root(), f"explorer-{info['genesis_id'][:8]}.db")
            self.srv, self.ix, self.api = ex.start_explorer(url, db, "127.0.0.1", self.args.port,
                                                            rps=12, poll=3, port_tries=20)
            threading.Thread(target=self.srv.serve_forever, daemon=True).start()
            link = f"http://127.0.0.1:{self.srv.server_address[1]}/"
            self.set(url=link, explorer="Explorer running at " + link, ready=True)
            if not self.args.no_browser:
                webbrowser.open(link)
            while not self.quitting:
                st = self.ix.state
                best = st.get("best_height")
                try:
                    idx = self.api.db.execute("SELECT MAX(height) h FROM blocks").fetchone()["h"]
                except Exception:
                    idx = None
                self.set(sync=(idx, best), node_state="ok" if st["node_ok"] else "bad",
                         error=st["error"])
                time.sleep(1)
        except Exception as e:  # show every failure to the person instead of dying silently
            self.set(error=str(e), node_state="bad")

    def shutdown(self):
        self.quitting = True
        try:
            if self.srv:
                threading.Thread(target=self.srv.shutdown, daemon=True).start()
        except Exception:
            pass
        if self.proc and self.stop_node_on_exit and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(8)
            except subprocess.TimeoutExpired:
                self.proc.kill()


# -------------------------------------------------------------------- front ends
def sync_text(s):
    if not s["sync"] or s["sync"][1] is None:
        return ""
    idx, best = s["sync"]
    idx = -1 if idx is None else idx
    if idx >= best - 1:
        return f"Synced: block {best:,}"
    return f"Indexing blocks: {idx:,} of {best:,}"


def run_console(ctl):
    import signal

    def _stop(*_):
        raise KeyboardInterrupt
    for name in ("SIGTERM", "SIGBREAK"):  # closing the console window / kill -TERM also clean up
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stop)
    threading.Thread(target=ctl.run, daemon=True).start()
    last = None
    try:
        while True:
            s = ctl.get()
            line = " | ".join(x for x in (s["node"], s["explorer"], sync_text(s), s["error"] and "ERROR: " + s["error"]) if x)
            if line != last:
                print(line, flush=True)
                last = line
            if s["error"] and not s["ready"]:
                return 1
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        ctl.shutdown()
    return 0


def run_gui(ctl):
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("BBC Explorer")
    root.geometry("520x300")
    root.minsize(460, 280)
    pad = {"padx": 18}
    ttk.Style().theme_use("clam" if "clam" in ttk.Style().theme_names() else ttk.Style().theme_use())
    tk.Label(root, text="BBC Explorer", font=("Segoe UI", 17, "bold")).pack(anchor="w", pady=(16, 0), **pad)
    tk.Label(root, text="Read-only view of the chain, on this PC.", fg="#5b6678").pack(anchor="w", **pad)

    node_var, exp_var, sync_var, err_var = (tk.StringVar() for _ in range(4))
    row = tk.Frame(root)
    row.pack(fill="x", pady=(16, 0), **pad)
    dot = tk.Canvas(row, width=14, height=14, highlightthickness=0)
    dot.pack(side="left")
    circle = dot.create_oval(2, 2, 12, 12, fill="#b8bfcc", outline="")
    tk.Label(row, textvariable=node_var, wraplength=440, justify="left", anchor="w").pack(side="left", padx=8)
    bar = ttk.Progressbar(root, mode="determinate", maximum=1000)
    bar.pack(fill="x", pady=(10, 4), **pad)
    tk.Label(root, textvariable=sync_var, anchor="w").pack(fill="x", **pad)
    tk.Label(root, textvariable=exp_var, anchor="w", fg="#5b6678").pack(fill="x", **pad)
    tk.Label(root, textvariable=err_var, anchor="w", fg="#c0392b", wraplength=480, justify="left").pack(fill="x", pady=(6, 0), **pad)

    btns = tk.Frame(root)
    btns.pack(side="bottom", fill="x", pady=16, **pad)
    open_btn = ttk.Button(btns, text="Open explorer", state="disabled",
                          command=lambda: webbrowser.open(ctl.get()["url"]))
    open_btn.pack(side="left")

    def quit_app():
        ctl.shutdown()
        root.destroy()
    ttk.Button(btns, text="Quit", command=quit_app).pack(side="right")
    root.protocol("WM_DELETE_WINDOW", quit_app)

    def refresh():
        s = ctl.get()
        node_var.set(s["node"])
        exp_var.set(s["explorer"])
        sync_var.set(sync_text(s))
        err_var.set(s["error"] or "")
        dot.itemconfigure(circle, fill={"ok": "#12856f", "bad": "#e2504f"}.get(s["node_state"], "#e0a31a"))
        if s["download"] is not None:
            bar.stop()
            bar.configure(mode="determinate", value=s["download"] * 1000)
        elif s["sync"] and s["sync"][1] is not None:
            idx, best = s["sync"]
            idx = -1 if idx is None else idx
            bar.stop()
            bar.configure(mode="determinate", value=1000 if idx >= best - 1 else 1000 * max(idx, 0) / max(best, 1))
        elif not s["error"]:
            bar.configure(mode="indeterminate")
            bar.step(8)
        open_btn.configure(state="normal" if s["ready"] else "disabled")
        root.after(400, refresh)

    threading.Thread(target=ctl.run, daemon=True).start()
    refresh()
    root.mainloop()
    return 0


def main():
    ap = argparse.ArgumentParser(description="BBC Explorer app")
    ap.add_argument("--node", help="use this node RPC URL (e.g. http://127.0.0.1:8645) and never start one")
    ap.add_argument("--node-dir", help="folder holding your node.toml (default: ~/bbc)")
    ap.add_argument("--node-binary", help="path to bbc-node(.exe) instead of searching/downloading")
    ap.add_argument("--port", type=int, default=8080, help="explorer web port (next free port is used if busy)")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--no-gui", action="store_true")
    args = ap.parse_args()
    ctl = Controller(args)
    if not args.no_gui:
        try:
            import tkinter  # noqa: F401
        except ImportError:
            print("tkinter is not available; running in console mode.")
            args.no_gui = True
    return run_console(ctl) if args.no_gui else run_gui(ctl)


if __name__ == "__main__":
    sys.exit(main())
