from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from .discovery import DiscoveryService
from .transfer import NodeIdentity, Peer, TransferResult, send_file, send_folder

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:  # Drag and drop is optional; the buttons still work.
    DND_FILES = None
    TkinterDnD = None

BG = "#0b1220"
CARD = "#121c2e"
CARD_ALT = "#18243a"
BORDER = "#26354f"
TEXT = "#edf2f7"
MUTED = "#94a3b8"
ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"
SUCCESS = "#34d399"
ERROR = "#fb7185"


def create_root() -> tk.Tk:
    if TkinterDnD is not None:
        return TkinterDnD.Tk()
    return tk.Tk()


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{size} B"


class CMDropApp:
    def __init__(
        self,
        root: tk.Tk,
        identity: NodeIdentity,
        downloads_dir: Path,
        http_port: int,
        discovery: DiscoveryService,
        events: queue.Queue,
        on_close: Callable[[], None],
    ) -> None:
        self.root = root
        self.identity = identity
        self.downloads_dir = downloads_dir
        self.http_port = http_port
        self.discovery = discovery
        self.events = events
        self.on_close_callback = on_close
        self.peers: dict[str, Peer] = {}
        self.selected_node_id: str | None = None
        self.transfer_active = False
        self.drop_hover_node_id: str | None = None

        self._configure_window()
        self._configure_styles()
        self._build()
        self.root.after(80, self._drain_events)
        self.root.protocol("WM_DELETE_WINDOW", self._close)

    def _configure_window(self) -> None:
        self.root.title("CMDrop · 局域网闪传")
        self.root.geometry("820x680")
        self.root.minsize(700, 560)
        self.root.configure(bg=BG)
        self.root.option_add("*Font", ("Microsoft YaHei UI", 10))

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            "Device.Treeview",
            background=CARD,
            fieldbackground=CARD,
            foreground=TEXT,
            rowheight=42,
            borderwidth=0,
            font=("Microsoft YaHei UI", 10),
        )
        style.configure(
            "Device.Treeview.Heading",
            background=CARD_ALT,
            foreground=MUTED,
            relief="flat",
            borderwidth=0,
            padding=(12, 10),
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        style.map(
            "Device.Treeview",
            background=[("selected", "#1d3b66")],
            foreground=[("selected", "#ffffff")],
        )
        style.map("Device.Treeview.Heading", background=[("active", CARD_ALT)])
        style.configure(
            "Drop.Horizontal.TProgressbar",
            troughcolor=CARD_ALT,
            background=ACCENT,
            bordercolor=CARD_ALT,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=8,
        )
        style.configure(
            "Dark.Vertical.TScrollbar",
            troughcolor=CARD,
            background=BORDER,
            bordercolor=CARD,
            arrowcolor=MUTED,
        )

    def _build(self) -> None:
        outer = tk.Frame(self.root, bg=BG, padx=28, pady=16)
        outer.pack(fill="both", expand=True)
        outer.grid_columnconfigure(0, weight=1)
        outer.grid_rowconfigure(3, weight=1)

        header = tk.Frame(outer, bg=BG)
        header.grid(row=0, column=0, sticky="ew")
        brand = tk.Frame(header, bg=BG)
        brand.pack(side="left")
        tk.Label(
            brand,
            text="CMDrop",
            bg=BG,
            fg=TEXT,
            font=("Microsoft YaHei UI", 22, "bold"),
        ).pack(anchor="w")
        tk.Label(
            brand,
            text="局域网文件闪传  ·  PoC",
            bg=BG,
            fg=MUTED,
            font=("Microsoft YaHei UI", 10),
        ).pack(anchor="w", pady=(2, 0))

        port_label = tk.Label(
            header,
            text=f"● 接收服务已启动  :{self.http_port}",
            bg="#102b2a",
            fg=SUCCESS,
            padx=14,
            pady=8,
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        port_label.pack(side="right", anchor="n", pady=(10, 0))

        local_card = tk.Frame(
            outer,
            bg=CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=18,
            pady=10,
        )
        local_card.grid(row=1, column=0, sticky="ew", pady=(14, 12))
        local_card.grid_columnconfigure(1, weight=1)
        tk.Label(
            local_card, text="本机", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 9)
        ).grid(row=0, column=0, sticky="w")
        tk.Label(
            local_card,
            text=self.identity.name,
            bg=CARD,
            fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).grid(row=0, column=1, sticky="w", padx=(14, 0))
        addresses = self.discovery.local_addresses
        address_text = f"{addresses[0]}:{self.http_port}" if addresses else f"未检测到局域网地址  ·  端口 {self.http_port}"
        tk.Label(
            local_card, text="地址", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 9)
        ).grid(row=1, column=0, sticky="w", pady=(5, 0))
        tk.Label(
            local_card, text=address_text, bg=CARD, fg="#cbd5e1", font=("Consolas", 10)
        ).grid(row=1, column=1, sticky="w", padx=(14, 0), pady=(5, 0))
        tk.Label(
            local_card, text="收到后自动保存到", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 9)
        ).grid(row=2, column=0, sticky="w", pady=(5, 0))
        tk.Label(
            local_card,
            text=str(self.downloads_dir),
            bg=CARD,
            fg="#cbd5e1",
            font=("Microsoft YaHei UI", 9),
            anchor="w",
        ).grid(row=2, column=1, sticky="w", padx=(14, 0), pady=(5, 0))

        devices_header = tk.Frame(outer, bg=BG)
        devices_header.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        tk.Label(
            devices_header,
            text="附近设备",
            bg=BG,
            fg=TEXT,
            font=("Microsoft YaHei UI", 13, "bold"),
        ).pack(side="left")
        self.count_label = tk.Label(
            devices_header, text="正在搜索…", bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 9)
        )
        self.count_label.pack(side="left", padx=(12, 0), pady=(4, 0))
        self.refresh_button = tk.Button(
            devices_header,
            text="立即刷新",
            command=self._refresh,
            bg=CARD_ALT,
            fg="#dbeafe",
            activebackground=BORDER,
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            padx=14,
            pady=6,
            cursor="hand2",
        )
        self.refresh_button.pack(side="right")

        tree_frame = tk.Frame(
            outer, bg=CARD, highlightbackground=BORDER, highlightthickness=1
        )
        tree_frame.grid(row=3, column=0, sticky="nsew")
        self.tree = ttk.Treeview(
            tree_frame,
            columns=("name", "address", "status"),
            show="headings",
            selectmode="browse",
            style="Device.Treeview",
            height=5,
        )
        self.tree.heading("name", text="设备", anchor="w")
        self.tree.heading("address", text="可达地址", anchor="w")
        self.tree.heading("status", text="状态", anchor="w")
        self.tree.column("name", width=260, minwidth=160, anchor="w")
        self.tree.column("address", width=220, minwidth=160, anchor="w")
        self.tree.column("status", width=120, minwidth=90, anchor="w")
        scrollbar = ttk.Scrollbar(
            tree_frame,
            orient="vertical",
            command=self.tree.yview,
            style="Dark.Vertical.TScrollbar",
        )
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.tree.tag_configure("online", foreground=SUCCESS)
        self.tree.tag_configure("drop_target", background="#1d3b66", foreground="#ffffff")
        self.tree.bind("<<TreeviewSelect>>", self._on_selection)
        self.tree.bind("<Double-1>", self._on_double_click)
        if DND_FILES is not None:
            self.tree.drop_target_register(DND_FILES)
            self.tree.dnd_bind("<<DropEnter>>", self._on_drop_position)
            self.tree.dnd_bind("<<DropPosition>>", self._on_drop_position)
            self.tree.dnd_bind("<<DropLeave>>", self._on_drop_leave)
            self.tree.dnd_bind("<<Drop>>", self._on_drop)

        self.empty_hint = tk.Label(
            tree_frame,
            text="正在自动发现同一局域网内的 CMDrop 设备…\n两台电脑都启动 CMDrop 即可，无需输入 IP 地址。",
            bg=CARD,
            fg=MUTED,
            justify="center",
            font=("Microsoft YaHei UI", 10),
            pady=28,
        )
        self.empty_hint.place(relx=0.5, rely=0.56, anchor="center")

        transfer_card = tk.Frame(
            outer,
            bg=CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=18,
            pady=10,
        )
        transfer_card.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        status_row = tk.Frame(transfer_card, bg=CARD)
        status_row.pack(fill="x")
        status_text = tk.Frame(status_row, bg=CARD)
        status_text.pack(side="left", fill="x", expand=True)
        self.status_label = tk.Label(
            status_text,
            text="选择一台设备开始发送",
            bg=CARD,
            fg=TEXT,
            font=("Microsoft YaHei UI", 10, "bold"),
            anchor="w",
        )
        self.status_label.pack(anchor="w")
        self.detail_label = tk.Label(
            status_text,
            text="选择文件或文件夹；也可以直接把文件、文件夹拖到具体设备上。",
            bg=CARD,
            fg=MUTED,
            font=("Microsoft YaHei UI", 9),
            anchor="w",
        )
        self.detail_label.pack(anchor="w", pady=(4, 0))
        actions = tk.Frame(status_row, bg=CARD)
        actions.pack(side="right", padx=(18, 0))
        self.folder_button = tk.Button(
            actions,
            text="选择文件夹",
            command=self._choose_folder,
            state="disabled",
            bg=CARD_ALT,
            fg="#ffffff",
            disabledforeground="#94a3b8",
            activebackground=ACCENT_HOVER,
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=14,
            pady=11,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self.folder_button.pack(side="left", padx=(0, 8))
        self.send_button = tk.Button(
            actions,
            text="选择文件",
            command=self._choose_file,
            state="disabled",
            bg=CARD_ALT,
            fg="#ffffff",
            disabledforeground="#94a3b8",
            activebackground=ACCENT_HOVER,
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=16,
            pady=11,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self.send_button.pack(side="left")
        self.progress = ttk.Progressbar(
            transfer_card,
            mode="determinate",
            maximum=100,
            style="Drop.Horizontal.TProgressbar",
        )
        self.progress.pack(fill="x", pady=(14, 0))
        tk.Label(
            outer,
            text="仅在信任的局域网内使用  ·  接收端会自动保存文件或解压文件夹，无需确认",
            bg=BG,
            fg="#64748b",
            font=("Microsoft YaHei UI", 8),
        ).grid(row=5, column=0, pady=(8, 0))

    def _set_send_enabled(self) -> None:
        enabled = bool(self.selected_node_id and self.selected_node_id in self.peers and not self.transfer_active)
        self.send_button.configure(
            state="normal" if enabled else "disabled",
            bg=ACCENT if enabled else CARD_ALT,
            cursor="hand2" if enabled else "arrow",
        )
        self.folder_button.configure(
            state="normal" if enabled else "disabled",
            bg=ACCENT if enabled else CARD_ALT,
            cursor="hand2" if enabled else "arrow",
        )

    def _refresh(self) -> None:
        self.discovery.refresh_now()
        if not self.transfer_active:
            self.detail_label.configure(text="正在向局域网发送探测，同时监听设备广播…")

    def _on_selection(self, _event: object | None = None) -> None:
        selection = self.tree.selection()
        self.selected_node_id = selection[0] if selection else None
        self._set_send_enabled()
        if self.selected_node_id in self.peers and not self.transfer_active:
            peer = self.peers[self.selected_node_id]
            self.status_label.configure(text=f"目标：{peer.name}", fg=TEXT)
            self.detail_label.configure(
                text=f"{peer.host}:{peer.port} 已通过 HTTP 探测，可以接收文件或文件夹。"
            )

    def _on_double_click(self, event: tk.Event) -> None:
        if self.tree.identify_row(event.y):
            self.root.after(20, self._choose_file)

    def _choose_file(self) -> None:
        if self.transfer_active or not self.selected_node_id:
            return
        peer = self.peers.get(self.selected_node_id)
        if peer is None:
            self._on_selection()
            return
        selected = filedialog.askopenfilename(title=f"选择要发送给 {peer.name} 的文件")
        if not selected:
            return
        source = Path(selected)
        self._start_transfer(peer, source)

    def _choose_folder(self) -> None:
        if self.transfer_active or not self.selected_node_id:
            return
        peer = self.peers.get(self.selected_node_id)
        if peer is None:
            self._on_selection()
            return
        selected = filedialog.askdirectory(title=f"选择要发送给 {peer.name} 的文件夹")
        if not selected:
            return
        self._start_transfer(peer, Path(selected))

    def _on_drop_position(self, event: object) -> str:
        if self.transfer_active:
            return getattr(event, "action", "copy")
        row = self._drop_row(event)
        if row not in self.peers:
            self._clear_drop_highlight()
            return getattr(event, "action", "copy")
        if row != self.drop_hover_node_id:
            self._clear_drop_highlight()
            self.drop_hover_node_id = row
            self.tree.item(row, tags=("online", "drop_target"))
        peer = self.peers[row]
        self.detail_label.configure(text=f"松开鼠标，立即发送到 {peer.name}。")
        return getattr(event, "action", "copy")

    def _on_drop_leave(self, event: object) -> str:
        self._clear_drop_highlight()
        return getattr(event, "action", "copy")

    def _on_drop(self, event: object) -> str:
        action = getattr(event, "action", "copy")
        row = self._drop_row(event)
        self._clear_drop_highlight()
        if self.transfer_active:
            return action
        peer = self.peers.get(row)
        if peer is None:
            self.status_label.configure(text="请拖到具体设备上", fg=ERROR)
            self.detail_label.configure(text="松开位置没有对应的在线设备，未发送任何内容。")
            return action
        try:
            paths = self.root.tk.splitlist(event.data)
        except (AttributeError, tk.TclError):
            paths = []
        if len(paths) != 1:
            messagebox.showwarning(
                "一次发送一个项目",
                "当前 PoC 一次只能发送一个文件或一个文件夹，请分开拖入。",
                parent=self.root,
            )
            return action
        source = Path(paths[0])
        if not source.exists():
            messagebox.showerror("无法发送", f"路径不存在：\n{source}", parent=self.root)
            return action
        self.selected_node_id = row
        self.tree.selection_set(row)
        self.tree.focus(row)
        self._start_transfer(peer, source)
        return action

    def _drop_row(self, event: object) -> str:
        y_root = getattr(event, "y_root", None)
        if y_root is None:
            return ""
        return self.tree.identify_row(int(y_root) - self.tree.winfo_rooty())

    def _clear_drop_highlight(self) -> None:
        row = self.drop_hover_node_id
        self.drop_hover_node_id = None
        if row and self.tree.exists(row):
            self.tree.item(row, tags=("online",))

    def _start_transfer(self, peer: Peer, source: Path) -> None:
        self.transfer_active = True
        self._set_send_enabled()
        self.refresh_button.configure(state="disabled")
        self.progress["value"] = 0
        noun = "文件夹" if source.is_dir() else "文件"
        self.status_label.configure(text=f"正在准备{noun} · {source.name}", fg=TEXT)
        self.detail_label.configure(
            text=f"正在打包文件夹…" if noun == "文件夹" else f"正在读取文件…"
        )

        def worker() -> None:
            last_update = 0.0

            def progress(sent: int, total: int) -> None:
                nonlocal last_update
                now = time.monotonic()
                if sent == total or now - last_update >= 0.05:
                    last_update = now
                    self.events.put(("progress", sent, total, peer.name))

            if source.is_dir():
                def folder_progress(phase: str, sent: int, total: int) -> None:
                    nonlocal last_update
                    now = time.monotonic()
                    if sent == total or now - last_update >= 0.05:
                        last_update = now
                        self.events.put(
                            ("folder_progress", phase, sent, total, peer.name)
                        )

                result = send_folder(
                    peer.host, peer.port, source, on_progress=folder_progress
                )
            else:
                result = send_file(
                    peer.host, peer.port, source, on_progress=progress
                )
            self.events.put(("sent", peer, source, result))

        threading.Thread(target=worker, name="cmdrop-send", daemon=True).start()

    def _drain_events(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "peers":
                    self._update_peers(event[1])
                elif kind == "progress":
                    _, sent, total, peer_name = event
                    percent = 100.0 if total == 0 else sent * 100.0 / total
                    self.progress["value"] = percent
                    self.detail_label.configure(
                        text=f"{percent:.0f}%  ·  {human_size(sent)} / {human_size(total)}  →  {peer_name}"
                    )
                elif kind == "folder_progress":
                    _, phase, sent, total, peer_name = event
                    percent = 100.0 if total == 0 else sent * 100.0 / total
                    if phase == "packing":
                        self.progress["value"] = percent
                        self.status_label.configure(
                            text=f"正在打包文件夹 · {percent:.0f}%", fg=TEXT
                        )
                        self.detail_label.configure(
                            text=f"{human_size(sent)} / {human_size(total)}  ·  正在生成临时压缩包"
                        )
                    else:
                        self.progress["value"] = percent
                        self.status_label.configure(
                            text=f"正在发送文件夹 · {percent:.0f}%", fg=TEXT
                        )
                        if sent >= total:
                            self.detail_label.configure(
                                text=f"上传完成，等待 {peer_name} 校验并解压…"
                            )
                        else:
                            self.detail_label.configure(
                                text=f"{human_size(sent)} / {human_size(total)}  →  {peer_name}"
                            )
                elif kind == "sent":
                    _, peer, source, result = event
                    self._finish_send(peer, source, result)
                elif kind == "received":
                    result = event[1]
                    if not self.transfer_active:
                        self.progress["value"] = 100
                        if result.kind == "folder":
                            self.status_label.configure(text="已收到一个文件夹", fg=SUCCESS)
                            self.detail_label.configure(
                                text=f"{result.saved_as}  ·  {result.item_count} 个文件  ·  {human_size(result.size)}  ·  已解压到 Downloads"
                            )
                        else:
                            self.status_label.configure(text="已收到一个文件", fg=SUCCESS)
                            self.detail_label.configure(
                                text=f"{result.saved_as}  ·  {human_size(result.size)}  ·  已保存到 Downloads"
                            )
        except queue.Empty:
            pass
        try:
            self.root.after(80, self._drain_events)
        except tk.TclError:
            pass

    def _update_peers(self, peers: list[Peer]) -> None:
        self.peers = {peer.node_id: peer for peer in peers}
        selected = self.selected_node_id
        for item in self.tree.get_children():
            self.tree.delete(item)
        for peer in peers:
            self.tree.insert(
                "",
                "end",
                iid=peer.node_id,
                values=(peer.name, f"{peer.host}:{peer.port}", "● 在线"),
                tags=("online",),
            )
        if selected in self.peers:
            self.tree.selection_set(selected)
            self.tree.focus(selected)
        else:
            self.selected_node_id = None

        if peers:
            self.empty_hint.place_forget()
            self.count_label.configure(text=f"发现 {len(peers)} 台可达设备")
        else:
            self.empty_hint.place(relx=0.5, rely=0.56, anchor="center")
            self.count_label.configure(text="正在搜索…")
            if not self.transfer_active:
                self.status_label.configure(text="等待发现设备", fg=TEXT)
                self.detail_label.configure(text="请确认另一台电脑已启动 CMDrop，且两台设备在同一 Wi-Fi。")
        self._set_send_enabled()

    def _finish_send(self, peer: Peer, source: Path, result: TransferResult) -> None:
        self.transfer_active = False
        self.refresh_button.configure(state="normal")
        self._set_send_enabled()
        if result.ok:
            self.progress["value"] = 100
            noun = "文件夹" if result.kind == "folder" else "文件"
            self.status_label.configure(text=f"{noun}发送成功 · {peer.name}", fg=SUCCESS)
            detail = f"{source.name}  ·  {human_size(result.size)}"
            if result.kind == "folder":
                detail += f"  ·  {result.item_count} 个文件"
            if result.saved_as != source.name:
                detail += f"  ·  对方保存为 {result.saved_as}"
            self.detail_label.configure(text=detail)
            action = "解压并保存为" if result.kind == "folder" else "保存为"
            messagebox.showinfo(
                "发送成功",
                f"{noun}已通过 HTTP 发送到 {peer.name}。\n\n对方{action}：{result.saved_as}\n"
                f"大小：{human_size(result.size)}"
                + (
                    f"\n文件数：{result.item_count}"
                    if result.kind == "folder"
                    else ""
                ),
                parent=self.root,
            )
        else:
            self.status_label.configure(text=f"发送失败 · {peer.name}", fg=ERROR)
            self.detail_label.configure(text=result.message)
            messagebox.showerror(
                "发送失败",
                f"内容未能发送到 {peer.name}。\n\n{result.message}",
                parent=self.root,
            )

    def _close(self) -> None:
        self.on_close_callback()
        self.root.destroy()

