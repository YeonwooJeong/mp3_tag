#!/usr/bin/env python3
"""Desktop GUI for the local MP3 tagging workflow.

This app wraps the existing music_tagger_domestic.py logic in a simple Tkinter UI:
- add individual MP3 files or whole folders
- choose recursive scanning
- dry-run mode
- optional artist/title overrides
- per-file stage display + live logs
- runs in a background thread so the window stays responsive

Run:
    python music_tagger_app.py
"""

from __future__ import annotations

import contextlib
import queue
import threading
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import music_tagger_domestic as tagger


@dataclass(frozen=True)
class InputItem:
    path: Path
    kind: str  # "file" or "folder"


class QueueStream:
    """File-like object that forwards text to a queue line-by-line."""

    def __init__(self, output_queue: "queue.Queue[dict]", kind: str) -> None:
        self.output_queue = output_queue
        self.kind = kind
        self._buffer = ""

    def write(self, text: str) -> int:
        if not text:
            return 0
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            if line.strip():
                self.output_queue.put({"kind": self.kind, "text": line.rstrip()})
        return len(text)

    def flush(self) -> None:
        if self._buffer.strip():
            self.output_queue.put({"kind": self.kind, "text": self._buffer.rstrip()})
        self._buffer = ""


class MusicTaggerApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Music Tagger")
        self.geometry("1060x780")
        self.minsize(960, 680)

        self.items: List[InputItem] = []
        self.worker: Optional[threading.Thread] = None
        self.output_queue: "queue.Queue[dict]" = queue.Queue()
        self.total_files = 0
        self.processed_files = 0
        self.running = False
        self.row_ids: dict[str, str] = {}

        self._build_ui()
        self.after(100, self._poll_queue)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)

        title = ttk.Label(outer, text="MP3 태그 자동 정리", font=("Segoe UI", 18, "bold"))
        title.pack(anchor="w", pady=(0, 8))

        subtitle = ttk.Label(
            outer,
            text="로컬 MP3 파일의 제목·아티스트·앨범·가사·앨범아트를 공개 메타데이터 소스에서 채워 넣습니다.",
            foreground="#555",
        )
        subtitle.pack(anchor="w", pady=(0, 10))

        config = ttk.LabelFrame(outer, text="입력")
        config.pack(fill=tk.X, pady=(0, 10))

        btn_row = ttk.Frame(config)
        btn_row.pack(fill=tk.X, padx=10, pady=10)
        ttk.Button(btn_row, text="MP3 파일 추가", command=self.add_files).pack(side=tk.LEFT)
        ttk.Button(btn_row, text="폴더 추가", command=self.add_folder).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(btn_row, text="선택 삭제", command=self.remove_selected).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(btn_row, text="전체 비우기", command=self.clear_items).pack(side=tk.LEFT, padx=(8, 0))

        list_frame = ttk.Frame(config)
        list_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
        self.listbox = tk.Listbox(list_frame, height=7, selectmode=tk.EXTENDED)
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.listbox.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.listbox.configure(yscrollcommand=scrollbar.set)

        options = ttk.LabelFrame(outer, text="옵션")
        options.pack(fill=tk.X, pady=(0, 10))

        opt_grid = ttk.Frame(options)
        opt_grid.pack(fill=tk.X, padx=10, pady=10)

        self.recursive_var = tk.BooleanVar(value=True)
        self.dry_run_var = tk.BooleanVar(value=False)
        self.no_rename_var = tk.BooleanVar(value=False)

        ttk.Checkbutton(opt_grid, text="하위 폴더까지 검색", variable=self.recursive_var).grid(row=0, column=0, sticky="w", padx=(0, 18), pady=3)
        ttk.Checkbutton(opt_grid, text="미리보기(dry-run)", variable=self.dry_run_var).grid(row=0, column=1, sticky="w", padx=(0, 18), pady=3)
        ttk.Checkbutton(opt_grid, text="파일명 변경 안 함", variable=self.no_rename_var).grid(row=0, column=2, sticky="w", padx=(0, 18), pady=3)

        ttk.Label(opt_grid, text="검색 아티스트명(선택)").grid(row=1, column=0, sticky="w", pady=(8, 3))
        ttk.Label(opt_grid, text="국내 표기 아티스트명(선택)").grid(row=1, column=1, sticky="w", pady=(8, 3))
        ttk.Label(opt_grid, text="스토어프론트(쉼표 구분)").grid(row=1, column=2, sticky="w", pady=(8, 3))

        self.artist_override_var = tk.StringVar(value="")
        self.artist_display_var = tk.StringVar(value="")
        self.storefronts_var = tk.StringVar(value=",".join(tagger.DEFAULT_STOREFRONTS))
        self.user_agent_var = tk.StringVar(value=tagger.DEFAULT_USER_AGENT)

        ttk.Entry(opt_grid, textvariable=self.artist_override_var, width=28).grid(row=2, column=0, sticky="we", padx=(0, 12))
        ttk.Entry(opt_grid, textvariable=self.artist_display_var, width=28).grid(row=2, column=1, sticky="we", padx=(0, 12))
        ttk.Entry(opt_grid, textvariable=self.storefronts_var, width=28).grid(row=2, column=2, sticky="we")

        ttk.Label(opt_grid, text="User-Agent").grid(row=3, column=0, sticky="w", pady=(10, 3))
        ttk.Entry(opt_grid, textvariable=self.user_agent_var, width=60).grid(row=4, column=0, columnspan=3, sticky="we")

        for col in range(3):
            opt_grid.grid_columnconfigure(col, weight=1)

        run_row = ttk.Frame(outer)
        run_row.pack(fill=tk.X, pady=(0, 10))
        self.start_button = ttk.Button(run_row, text="처리 시작", command=self.start_processing)
        self.start_button.pack(side=tk.LEFT)
        self.progress_label = ttk.Label(run_row, text="대기 중")
        self.progress_label.pack(side=tk.LEFT, padx=12)
        self.current_file_label = ttk.Label(run_row, text="현재 파일: -")
        self.current_file_label.pack(side=tk.LEFT, padx=12)

        self.progress = ttk.Progressbar(outer, mode="determinate")
        self.progress.pack(fill=tk.X, pady=(0, 10))

        stage_frame = ttk.LabelFrame(outer, text="파일별 단계")
        stage_frame.pack(fill=tk.BOTH, expand=False, pady=(0, 10))

        stage_container = ttk.Frame(stage_frame)
        stage_container.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        self.stage_tree = ttk.Treeview(stage_container, columns=("stage", "detail"), show="tree headings", height=8)
        self.stage_tree.heading("#0", text="파일")
        self.stage_tree.heading("stage", text="단계")
        self.stage_tree.heading("detail", text="세부 상태")
        self.stage_tree.column("#0", width=380, anchor="w")
        self.stage_tree.column("stage", width=170, anchor="w")
        self.stage_tree.column("detail", width=420, anchor="w")
        stage_scroll = ttk.Scrollbar(stage_container, orient=tk.VERTICAL, command=self.stage_tree.yview)
        stage_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.stage_tree.configure(yscrollcommand=stage_scroll.set)
        self.stage_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        log_frame = ttk.LabelFrame(outer, text="로그")
        log_frame.pack(fill=tk.BOTH, expand=True)
        self.log = tk.Text(log_frame, wrap=tk.WORD, height=18)
        self.log.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_scroll = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log.yview)
        log_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.log.configure(yscrollcommand=log_scroll.set)

        footer = ttk.Label(
            outer,
            text="팁: 폴더를 추가한 뒤 '하위 폴더까지 검색'을 켜면 전체 음악 라이브러리를 한 번에 처리할 수 있습니다.",
            foreground="#666",
        )
        footer.pack(anchor="w", pady=(8, 0))

    def add_files(self) -> None:
        paths = filedialog.askopenfilenames(
            title="MP3 파일 선택",
            filetypes=[("MP3 파일", "*.mp3"), ("모든 파일", "*.*")],
        )
        if not paths:
            return
        self._add_paths([Path(p) for p in paths], kind="file")

    def add_folder(self) -> None:
        folder = filedialog.askdirectory(title="폴더 선택")
        if not folder:
            return
        self._add_paths([Path(folder)], kind="folder")

    def _add_paths(self, paths: Iterable[Path], kind: str) -> None:
        existing = {item.path.resolve() for item in self.items}
        added = 0
        for path in paths:
            resolved = path.expanduser().resolve()
            if resolved in existing:
                continue
            if kind == "file" and not resolved.is_file():
                continue
            if kind == "folder" and not resolved.is_dir():
                continue
            self.items.append(InputItem(path=resolved, kind=kind))
            existing.add(resolved)
            added += 1
        self._refresh_listbox()
        if added:
            self._log(f"추가됨: {added}개")

    def remove_selected(self) -> None:
        selected = list(self.listbox.curselection())
        if not selected:
            return
        for idx in reversed(selected):
            del self.items[idx]
        self._refresh_listbox()

    def clear_items(self) -> None:
        self.items.clear()
        self._refresh_listbox()
        self._clear_stage_table()

    def _refresh_listbox(self) -> None:
        self.listbox.delete(0, tk.END)
        for item in self.items:
            prefix = "📄" if item.kind == "file" else "📁"
            self.listbox.insert(tk.END, f"{prefix} {item.path}")

    def _log(self, text: str) -> None:
        self.log.insert(tk.END, text + "\n")
        self.log.see(tk.END)

    def _clear_stage_table(self) -> None:
        for item in self.stage_tree.get_children(""):
            self.stage_tree.delete(item)
        self.row_ids.clear()

    def _set_stage_row(self, path: str, stage: str, detail: str) -> None:
        iid = self.row_ids.get(path)
        if iid is None:
            return
        self.stage_tree.set(iid, "stage", stage)
        self.stage_tree.set(iid, "detail", detail)
        self.stage_tree.see(iid)

    def start_processing(self) -> None:
        if self.running:
            return
        if not self.items:
            messagebox.showwarning("음악 파일 없음", "먼저 MP3 파일이나 폴더를 추가해 주세요.")
            return

        self.running = True
        self.start_button.configure(state=tk.DISABLED)
        self.progress_label.configure(text="준비 중")
        self.current_file_label.configure(text="현재 파일: -")
        self.log.delete("1.0", tk.END)
        self._clear_stage_table()

        files = self._collect_files()
        if not files:
            self.running = False
            self.start_button.configure(state=tk.NORMAL)
            messagebox.showwarning("MP3 없음", "선택한 위치에서 MP3 파일을 찾지 못했습니다.")
            return
        for path in files:
            iid = self.stage_tree.insert("", tk.END, text=path.name, values=("대기", ""))
            self.row_ids[str(path.resolve())] = iid

        self.worker = threading.Thread(target=self._worker_main, daemon=True)
        self.worker.start()

    def _collect_files(self) -> List[Path]:
        files: List[Path] = []
        recursive = bool(self.recursive_var.get())
        for item in self.items:
            if item.kind == "file":
                if item.path.suffix.lower() == ".mp3" and item.path.is_file():
                    files.append(item.path)
            else:
                files.extend(tagger.iter_mp3_files(item.path, recursive))
        seen = set()
        unique: List[Path] = []
        for path in files:
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            unique.append(resolved)
        return unique

    def _worker_main(self) -> None:
        try:
            files = self._collect_files()
            if not files:
                self.output_queue.put({"kind": "log", "text": "처리할 MP3 파일을 찾지 못했습니다."})
                self.output_queue.put({"kind": "done", "value": 0})
                return

            self.total_files = len(files)
            self.processed_files = 0
            self.output_queue.put({"kind": "meta", "text": f"총 {self.total_files}개 파일 처리 준비 완료"})

            storefronts = [s.strip() for s in self.storefronts_var.get().split(",") if s.strip()]
            mb = tagger.MusicBrainzClient(user_agent=self.user_agent_var.get().strip() or tagger.DEFAULT_USER_AGENT)
            apple = tagger.AppleSearchClient(storefronts=storefronts or list(tagger.DEFAULT_STOREFRONTS))
            deezer = tagger.DeezerClient()
            bugs = tagger.BugsClient()
            lyrics_client = tagger.LyricsClient(access_token=None)
            lrclib_client = tagger.LRCLIBLyricsClient(user_agent=self.user_agent_var.get().strip() or tagger.DEFAULT_USER_AGENT)

            artist_override = self.artist_override_var.get().strip() or None
            artist_display_override = self.artist_display_var.get().strip() or None
            dry_run = bool(self.dry_run_var.get())
            rename_file = not bool(self.no_rename_var.get())

            stdout_stream = QueueStream(self.output_queue, kind="log")
            stderr_stream = QueueStream(self.output_queue, kind="log")

            def stage_cb(path_str: str, stage: str, detail: str) -> None:
                self.output_queue.put({"kind": "stage", "path": path_str, "stage": stage, "detail": detail})

            for path in files:
                self.output_queue.put({"kind": "current", "text": path.name})
                self.output_queue.put({"kind": "stage", "path": str(path.resolve()), "stage": "대기", "detail": "처리 시작"})
                try:
                    with contextlib.redirect_stdout(stdout_stream), contextlib.redirect_stderr(stderr_stream):
                        tagger.process_file(
                            path,
                            mb,
                            apple,
                            deezer,
                            bugs,
                            lyrics_client,
                            lrclib_client,
                            artist_override,
                            None,
                            artist_display_override=artist_display_override,
                            rename_file=rename_file,
                            dry_run=dry_run,
                            progress_callback=lambda stage, detail, p=str(path.resolve()): stage_cb(p, stage, detail),
                        )
                except Exception as exc:
                    self.output_queue.put({"kind": "log", "text": f"[ERROR] {path.name}: {exc}"})
                    self.output_queue.put({"kind": "log", "text": traceback.format_exc()})
                    self.output_queue.put({"kind": "stage", "path": str(path.resolve()), "stage": "오류", "detail": str(exc)})
                finally:
                    self.processed_files += 1
                    self.output_queue.put({"kind": "progress", "value": self.processed_files})

            self.output_queue.put({"kind": "done", "value": self.processed_files})
        except Exception as exc:
            self.output_queue.put({"kind": "log", "text": f"[FATAL] {exc}"})
            self.output_queue.put({"kind": "log", "text": traceback.format_exc()})
            self.output_queue.put({"kind": "done", "value": 0})

    def _poll_queue(self) -> None:
        try:
            while True:
                message = self.output_queue.get_nowait()
                kind = message.get("kind")
                if kind == "log":
                    self._log(str(message.get("text", "")))
                elif kind == "meta":
                    self.progress_label.configure(text=str(message.get("text", "")))
                elif kind == "current":
                    self.current_file_label.configure(text=f"현재 파일: {message.get('text', '-')}")
                elif kind == "stage":
                    path = str(message.get("path", ""))
                    stage = str(message.get("stage", ""))
                    detail = str(message.get("detail", ""))
                    self._set_stage_row(path, stage, detail)
                    if path:
                        self._log(f"[{Path(path).name}] {stage} - {detail}".rstrip(" -"))
                elif kind == "progress":
                    done = int(message.get("value", 0))
                    self.progress["maximum"] = max(self.total_files, 1)
                    self.progress["value"] = done
                    self.progress_label.configure(text=f"{done}/{self.total_files}")
                elif kind == "done":
                    done = int(message.get("value", 0))
                    if self.total_files:
                        self.progress["value"] = self.total_files
                    self.progress_label.configure(text=f"완료: {done}개")
                    self.current_file_label.configure(text="현재 파일: -")
                    self.start_button.configure(state=tk.NORMAL)
                    self.running = False
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)


def main() -> None:
    app = MusicTaggerApp()
    app.mainloop()


if __name__ == "__main__":
    main()
