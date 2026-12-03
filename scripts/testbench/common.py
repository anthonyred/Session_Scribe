"""
Shared helpers for scripts/testbench:
- File hashing, audio loading/duration probing (ffmpeg/ffprobe hidden via subprocess_utils)
- Transcript parser supporting [Alias (Role)] / [Alias] / [Overlapping...] / [Unidentified] / [Audience]
- App-integrated passphrase unlock helper (zero passphrase persistence or logging)
- Native dependency-free CSV & XLSX (with Excel DataValidation dropdown) label-sheet reader/writer
"""

from __future__ import annotations

import csv
import getpass
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tkinter as tk
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
import zipfile

import numpy as np
import soundfile as sf

# Ensure repo root is importable when executed as script or -m
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scribe_core.audio_extractor import extract_audio_in_memory
from scribe_core.subprocess_utils import run_hidden
from scribe_core.vault_v2 import VaultV2StorageEngine
from scribe_core.voice_vault import VoiceVault

DEFAULT_BENCH_ROOT = r"D:\Events\Dev_Bench"
BENCH_SUBDIRS = ("solo", "panel", "truth", "reports")
DEFAULT_SAMPLE_RATE = 16000

_TS_LINE_RE = re.compile(
    r"^\[([^\]]+)\]\s*\[(\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s*-\s*(\d{2}:\d{2}:\d{2}(?:\.\d+)?)\]\s*(.*)$"
)
_LABEL_ROLE_RE = re.compile(r"^(.*?)\s*\(([^()]+)\)\s*$")


def sha256_file(path: str, chunk_size: int = 1024 * 1024) -> str:
    """Computes lowercase hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def get_media_duration_seconds(media_path: str) -> float:
    """Returns duration in seconds via soundfile (WAV/FLAC) or hidden ffprobe."""
    ext = os.path.splitext(media_path)[1].lower()
    if ext in (".wav", ".flac", ".ogg"):
        try:
            info = sf.info(media_path)
            return float(info.duration)
        except Exception:
            pass
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        media_path,
    ]
    res = run_hidden(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode == 0 and res.stdout.strip():
        return float(res.stdout.strip())
    raise RuntimeError(f"Could not determine media duration for {media_path}: {res.stderr.strip()}")


def load_mono_16k_audio(
    media_path: str,
    time_range: Optional[Tuple[float, float]] = None,
) -> Tuple[np.ndarray, int]:
    """
    Loads audio from WAV/FLAC directly via soundfile or from video containers
    via extract_audio_in_memory (hidden ffmpeg). Returns (float32_mono_pcm, 16000).
    """
    ext = os.path.splitext(media_path)[1].lower()
    if ext in (".wav", ".flac"):
        info = sf.info(media_path)
        sr = int(info.samplerate)
        start_frame = 0
        frames = -1
        if time_range is not None:
            s_sec = max(0.0, float(time_range[0]))
            e_sec = max(s_sec, float(time_range[1]))
            start_frame = int(round(s_sec * sr))
            frames = max(0, int(round((e_sec - s_sec) * sr)))
        data, sr = sf.read(media_path, start=start_frame, frames=frames, dtype="float32")
        if data.ndim > 1:
            data = np.mean(data, axis=1).astype(np.float32)
        if sr != DEFAULT_SAMPLE_RATE and len(data) > 0:
            # Resample cleanly via linear interpolation to 16 kHz if WAV sample rate differs
            new_len = max(1, int(round(len(data) * (DEFAULT_SAMPLE_RATE / float(sr)))))
            old_x = np.linspace(0.0, 1.0, num=len(data), endpoint=False)
            new_x = np.linspace(0.0, 1.0, num=new_len, endpoint=False)
            data = np.interp(new_x, old_x, data).astype(np.float32)
            sr = DEFAULT_SAMPLE_RATE
        return data.astype(np.float32), sr

    wav_bytes = extract_audio_in_memory(media_path, time_range=time_range)
    data, sr = sf.read(io.BytesIO(wav_bytes), dtype="float32")
    if data.ndim > 1:
        data = np.mean(data, axis=1).astype(np.float32)
    return data.astype(np.float32), int(sr)


def parse_timestamp_to_seconds(ts: Any) -> float:
    """Parses 'HH:MM:SS.mmm', 'MM:SS.mmm', or numeric string into seconds."""
    if isinstance(ts, (int, float)):
        return float(ts)
    s = str(ts or "").strip()
    if not s:
        return 0.0
    if ":" not in s:
        return float(s)
    parts = s.split(":")
    if len(parts) == 3:
        h, m, sec = parts
        return int(h) * 3600.0 + int(m) * 60.0 + float(sec)
    if len(parts) == 2:
        m, sec = parts
        return int(m) * 60.0 + float(sec)
    return float(s)


def format_timestamp(seconds: float) -> str:
    """Formats seconds as HH:MM:SS.mmm."""
    sec = max(0.0, float(seconds))
    total_ms = int(round(sec * 1000))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def _parse_tag(raw_tag: str) -> Tuple[str, str, bool, List[str]]:
    """
    Parses a transcript tag inside brackets.
    Returns (canonical_label, role, is_overlapping, overlapping_labels).
    """
    tag = raw_tag.strip()
    low = tag.lower()
    if low == "unidentified" or tag == "[Unidentified]":
        return "[Unidentified]", "", False, []
    if low == "audience" or tag == "[Audience]":
        return "[Audience]", "Audience", False, []
    if low == "overlapping" or low.startswith("overlapping:"):
        ov_labels: List[str] = []
        if ":" in tag:
            rhs = tag.split(":", 1)[1].strip()
            for part in rhs.split(","):
                p = part.strip()
                m = _LABEL_ROLE_RE.match(p)
                ov_labels.append(m.group(1).strip() if m else p)
        return "[Overlapping]", "", True, [lbl for lbl in ov_labels if lbl]

    m = _LABEL_ROLE_RE.match(tag)
    if m:
        return m.group(1).strip(), m.group(2).strip(), False, []
    return tag, "", False, []


def parse_transcript_file(path: str) -> Dict[str, Any]:
    """
    Parses a Session Scribe transcript file into metadata + ordered turn dicts.
    """
    turns: List[Dict[str, Any]] = []
    header: Dict[str, str] = {}
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for idx, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            m = _TS_LINE_RE.match(line)
            if m:
                raw_tag, start_s, end_s, text = m.groups()
                start_sec = parse_timestamp_to_seconds(start_s)
                end_sec = parse_timestamp_to_seconds(end_s)
                label, role, is_ov, ov_labels = _parse_tag(raw_tag)
                turns.append({
                    "line_no": idx,
                    "start": start_sec,
                    "end": max(start_sec, end_sec),
                    "duration": max(0.0, end_sec - start_sec),
                    "label": label,
                    "role": role,
                    "is_overlapping": is_ov,
                    "overlapping_labels": ov_labels,
                    "text": text.strip(),
                })
            elif ":" in line and not line.startswith("-"):
                k, v = line.split(":", 1)
                header[k.strip().lower()] = v.strip()
    return {"path": os.path.abspath(path), "header": header, "turns": turns}


def unlock_vault_through_app(
    vault: Optional[VoiceVault] = None,
    vault_dir: Optional[str] = None,
    use_gui: bool = True,
    passphrase_prompt: Optional[Callable[[str], str]] = None,
) -> Tuple[VoiceVault, VaultV2StorageEngine]:
    """
    Unlocks the Voice Vault using the app's UnlockVaultDialog (when GUI is enabled and
    available) or terminal getpass fallback. Never stores or logs any passphrase.
    """
    v = vault or VoiceVault(keys_dir=vault_dir)
    if v.is_unlocked():
        return v, VaultV2StorageEngine(v)

    if not v.is_initialized():
        raise RuntimeError("Voice Vault is not initialized on this machine.")

    if passphrase_prompt is not None:
        pwd = passphrase_prompt("Enter Voice Vault passphrase: ")
        ok, msg = v.unlock(pwd)
        del pwd
        if not ok:
            raise RuntimeError(f"Vault unlock failed: {msg}")
        return v, VaultV2StorageEngine(v)

    if use_gui:
        try:
            from gui.vault_dialog import UnlockVaultDialog

            root = tk.Tk()
            root.withdraw()
            try:
                dlg = UnlockVaultDialog(root, v)
                root.wait_window(dlg)
            finally:
                try:
                    root.destroy()
                except Exception:
                    pass
            if v.is_unlocked():
                return v, VaultV2StorageEngine(v)
            raise RuntimeError("Vault unlock cancelled by user.")
        except tk.TclError:
            pass

    pwd = getpass.getpass("Voice Vault passphrase: ")
    ok, msg = v.unlock(pwd)
    del pwd
    if not ok:
        raise RuntimeError(f"Vault unlock failed: {msg}")
    return v, VaultV2StorageEngine(v)


def sanitize_bench_root(bench_root: Optional[str]) -> str:
    return os.path.abspath(bench_root or DEFAULT_BENCH_ROOT)


def ensure_bench_dirs(bench_root: str) -> Dict[str, str]:
    root = sanitize_bench_root(bench_root)
    paths = {"root": root}
    for sub in BENCH_SUBDIRS:
        p = os.path.join(root, sub)
        os.makedirs(p, exist_ok=True)
        paths[sub] = p
    return paths


# ---------------------------------------------------------------------------
# Dependency-free CSV & XLSX Label Sheet I/O (with Excel DataValidation dropdown)
# ---------------------------------------------------------------------------

LABEL_SHEET_COLUMNS = [
    "turn_id",
    "start",
    "end",
    "duration_sec",
    "text_snippet",
    "true_speaker",
    "notes",
]


def _col_letter(col_idx_1based: int) -> str:
    res = []
    n = col_idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res.append(chr(ord("A") + rem))
    return "".join(reversed(res))


def write_label_csv(path: str, rows: Sequence[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=LABEL_SHEET_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in LABEL_SHEET_COLUMNS})


def read_label_csv(path: str) -> List[Dict[str, Any]]:
    with open(path, "r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        return [dict(r) for r in reader]


def write_label_xlsx(
    path: str,
    rows: Sequence[Dict[str, Any]],
    dropdown_choices: Sequence[str],
) -> None:
    """
    Writes a clean OOXML .xlsx workbook with inline strings, bold header style,
    and an Excel DataValidation list dropdown referencing a hidden 'Choices' sheet
    so even long roster lists work cleanly without the 255-char Excel inline limit.
    """
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    choices_clean = [str(c).strip() for c in dropdown_choices if str(c).strip()]
    if not choices_clean:
        choices_clean = ["[Unknown]", "[Audience]", "[Overlapping]"]

    def _inline_cell(ref: str, val: Any, style_idx: int = 0) -> str:
        s = "" if val is None else str(val)
        return f'<c r="{ref}" t="inlineStr" s="{style_idx}"><is><t>{xml_escape(s)}</t></is></c>'

    # Sheet 1: Turns
    sheet1_rows = []
    hdr_cells = "".join(
        _inline_cell(f"{_col_letter(ci)}1", col, style_idx=1)
        for ci, col in enumerate(LABEL_SHEET_COLUMNS, start=1)
    )
    sheet1_rows.append(f'<row r="1">{hdr_cells}</row>')

    max_row = max(2, len(rows) + 1)
    for ri, row in enumerate(rows, start=2):
        cells = []
        for ci, col in enumerate(LABEL_SHEET_COLUMNS, start=1):
            ref = f"{_col_letter(ci)}{ri}"
            val = row.get(col, "")
            if col == "duration_sec" and val not in ("", None):
                cells.append(f'<c r="{ref}" s="0"><v>{float(val):.3f}</v></c>')
            else:
                cells.append(_inline_cell(ref, val, style_idx=0))
        sheet1_rows.append(f'<row r="{ri}">{"".join(cells)}</row>')

    true_col = _col_letter(LABEL_SHEET_COLUMNS.index("true_speaker") + 1)
    dv_sqref = f"{true_col}2:{true_col}{max_row}"
    choices_end_row = len(choices_clean)

    sheet1_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<cols>'
        '<col min="1" max="1" width="10" customWidth="1"/>'
        '<col min="2" max="3" width="15" customWidth="1"/>'
        '<col min="4" max="4" width="13" customWidth="1"/>'
        '<col min="5" max="5" width="58" customWidth="1"/>'
        '<col min="6" max="6" width="26" customWidth="1"/>'
        '<col min="7" max="7" width="24" customWidth="1"/>'
        '</cols>'
        f'<sheetData>{"".join(sheet1_rows)}</sheetData>'
        f'<dataValidations count="1">'
        f'<dataValidation type="list" allowBlank="1" showInputMessage="1" showErrorMessage="0" sqref="{dv_sqref}">'
        f'<formula1>=Choices!$A$1:$A${choices_end_row}</formula1>'
        '</dataValidation>'
        '</dataValidations>'
        '</worksheet>'
    )

    # Sheet 2: Choices
    choice_rows = "".join(
        f'<row r="{idx}">{_inline_cell(f"A{idx}", ch, style_idx=0)}</row>'
        for idx, ch in enumerate(choices_clean, start=1)
    )
    sheet2_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{choice_rows}</sheetData>'
        '</worksheet>'
    )

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets>'
        '<sheet name="LabelSheet" sheetId="1" r:id="rId1"/>'
        '<sheet name="Choices" sheetId="2" state="hidden" r:id="rId2"/>'
        '</sheets>'
        '</workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="10"/><name val="Calibri"/></font>'
        '<font><b/><sz val="10"/><name val="Calibri"/></font>'
        '</fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0"/>'
        '</cellXfs>'
        '</styleSheet>'
    )

    tmp_path = path + ".tmp"
    with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml)
    os.replace(tmp_path, path)


def _xlsx_col_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def read_label_xlsx(path: str) -> List[Dict[str, Any]]:
    """Reads first worksheet from an .xlsx file (supports sharedStrings and inlineStr)."""
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path, "r") as zf:
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall("s:si", ns):
                parts = [t.text or "" for t in si.iter(f"{{{ns['s']}}}t")]
                shared_strings.append("".join(parts))

        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in zf.namelist():
            cands = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet"))
            sheet_name = cands[0]
        ws_root = ET.fromstring(zf.read(sheet_name))

    parsed_rows: List[List[str]] = []
    for row_el in ws_root.findall(".//s:sheetData/s:row", ns):
        row_map: Dict[int, str] = {}
        max_col = 0
        for c_el in row_el.findall("s:c", ns):
            ref = c_el.attrib.get("r", "")
            ci = _xlsx_col_index(ref) if ref else len(row_map)
            max_col = max(max_col, ci)
            ctype = c_el.attrib.get("t", "")
            val = ""
            if ctype == "inlineStr":
                parts = [t.text or "" for t in c_el.iter(f"{{{ns['s']}}}t")]
                val = "".join(parts)
            elif ctype == "s":
                v_el = c_el.find("s:v", ns)
                if v_el is not None and v_el.text is not None:
                    idx = int(v_el.text)
                    val = shared_strings[idx] if 0 <= idx < len(shared_strings) else ""
            elif ctype == "str":
                v_el = c_el.find("s:v", ns)
                val = v_el.text or "" if v_el is not None else ""
            else:
                v_el = c_el.find("s:v", ns)
                val = v_el.text or "" if v_el is not None else ""
            row_map[ci] = val
        row_list = [row_map.get(i, "") for i in range(max_col + 1)]
        parsed_rows.append(row_list)

    if not parsed_rows:
        return []
    headers = [str(h).strip() for h in parsed_rows[0]]
    out: List[Dict[str, Any]] = []
    for r in parsed_rows[1:]:
        if not any(str(x).strip() for x in r):
            continue
        item = {headers[i]: (r[i] if i < len(r) else "") for i in range(len(headers)) if headers[i]}
        out.append(item)
    return out


def read_label_sheet(path: str) -> List[Dict[str, Any]]:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".xlsx":
        return read_label_xlsx(path)
    return read_label_csv(path)


# ---------------------------------------------------------------------------
# Bench discovery & auto-detection (D:\Events\Dev_Bench\ layouts)
# ---------------------------------------------------------------------------

def discover_bench_transcripts(bench_root: str) -> List[str]:
    """
    Finds transcript .txt files under:
      - <bench_root>\\scribe\\transcripts\\*.txt
      - <bench_root>\\*\\scribe\\transcripts\\*.txt
    Ignores subdirectories such as old/ or history/.
    """
    root = sanitize_bench_root(bench_root)
    if not os.path.isdir(root):
        return []

    candidate_dirs: List[str] = []
    direct_tx = os.path.join(root, "scribe", "transcripts")
    if os.path.isdir(direct_tx):
        candidate_dirs.append(direct_tx)

    try:
        for entry in sorted(os.listdir(root)):
            sub = os.path.join(root, entry)
            if not os.path.isdir(sub) or entry.lower() in ("scribe", "solo", "panel", "truth", "reports"):
                continue
            sub_tx = os.path.join(sub, "scribe", "transcripts")
            if os.path.isdir(sub_tx):
                candidate_dirs.append(sub_tx)
    except OSError:
        pass

    found: List[str] = []
    seen = set()
    for tdir in candidate_dirs:
        try:
            for fname in sorted(os.listdir(tdir)):
                if not fname.lower().endswith(".txt"):
                    continue
                if fname.lower().endswith("_combined.txt"):
                    continue
                fpath = os.path.abspath(os.path.join(tdir, fname))
                if os.path.isfile(fpath) and fpath not in seen:
                    seen.add(fpath)
                    found.append(fpath)
        except OSError:
            continue
    return found


def discover_bench_manifests(bench_root: str) -> List[Dict[str, str]]:
    """
    Finds manifest.json files under <bench_root>\\scribe\\manifest.json and
    <bench_root>\\*\\scribe\\manifest.json that contain an event_id.
    """
    root = sanitize_bench_root(bench_root)
    if not os.path.isdir(root):
        return []

    manifest_paths: List[str] = []
    direct = os.path.join(root, "scribe", "manifest.json")
    if os.path.isfile(direct):
        manifest_paths.append(direct)

    try:
        for entry in sorted(os.listdir(root)):
            sub = os.path.join(root, entry)
            if not os.path.isdir(sub) or entry.lower() in ("scribe", "solo", "panel", "truth", "reports"):
                continue
            cand = os.path.join(sub, "scribe", "manifest.json")
            if os.path.isfile(cand):
                manifest_paths.append(cand)
    except OSError:
        pass

    out: List[Dict[str, str]] = []
    seen_paths = set()
    for mp in manifest_paths:
        abs_mp = os.path.abspath(mp)
        if abs_mp in seen_paths:
            continue
        seen_paths.add(abs_mp)
        try:
            with open(abs_mp, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            ev = data.get("event", {}) if isinstance(data, dict) else {}
            eid = str(ev.get("event_id") or "").strip()
            ename = str(ev.get("name") or "").strip()
            if eid:
                out.append({
                    "manifest_path": abs_mp,
                    "event_root": os.path.dirname(os.path.dirname(abs_mp)),
                    "event_id": eid,
                    "event_name": ename,
                })
        except Exception:
            continue
    return out


def discover_bench_clusters_dirs(bench_root: str) -> List[str]:
    """Finds scribe\\state\\clusters directories containing at least one .json file."""
    root = sanitize_bench_root(bench_root)
    if not os.path.isdir(root):
        return []

    candidates: List[str] = []
    direct = os.path.join(root, "scribe", "state", "clusters")
    if os.path.isdir(direct):
        candidates.append(direct)
    try:
        for entry in sorted(os.listdir(root)):
            sub = os.path.join(root, entry)
            if not os.path.isdir(sub) or entry.lower() in ("scribe", "solo", "panel", "truth", "reports"):
                continue
            cand = os.path.join(sub, "scribe", "state", "clusters")
            if os.path.isdir(cand):
                candidates.append(cand)
    except OSError:
        pass

    out: List[str] = []
    seen = set()
    for cdir in candidates:
        abs_c = os.path.abspath(cdir)
        if abs_c in seen:
            continue
        try:
            if any(f.lower().endswith(".json") for f in os.listdir(abs_c)):
                seen.add(abs_c)
                out.append(abs_c)
        except OSError:
            continue
    return out


def infer_event_id_for_transcript(transcript_path: str) -> Optional[str]:
    """Reads event_id from the sibling scribe\\manifest.json of a transcript path if present."""
    abs_tx = os.path.abspath(transcript_path)
    tx_dir = os.path.dirname(abs_tx)
    if os.path.basename(tx_dir).lower() == "transcripts":
        scribe_dir = os.path.dirname(tx_dir)
        mp = os.path.join(scribe_dir, "manifest.json")
        if os.path.isfile(mp):
            try:
                with open(mp, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                eid = str((data.get("event") or {}).get("event_id") or "").strip()
                if eid:
                    return eid
            except Exception:
                pass
    return None


def resolve_bench_transcript(bench_root: str, transcript_path: Optional[str] = None) -> Tuple[str, bool]:
    """
    Returns (transcript_path, was_auto_detected).
    Raises ValueError with clear candidate listing if missing or ambiguous.
    """
    if transcript_path:
        return transcript_path, False

    cands = discover_bench_transcripts(bench_root)
    if not cands:
        raise ValueError(
            f"No transcript .txt files found under '{sanitize_bench_root(bench_root)}' "
            f"(checked scribe\\transcripts\\). Pass --transcript explicitly."
        )
    if len(cands) > 1:
        listing = "\n".join(f"  - {p}" for p in cands)
        raise ValueError(
            f"Multiple transcript candidates found under '{sanitize_bench_root(bench_root)}' ({len(cands)}); "
            f"pass --transcript to pick one:\n{listing}"
        )
    return cands[0], True


def resolve_bench_event_id(
    bench_root: str,
    event_id: Optional[str] = None,
    transcript_path: Optional[str] = None,
    required: bool = False,
) -> Tuple[Optional[str], bool]:
    """
    Returns (event_id, was_auto_detected).
    Raises ValueError with clear candidate listing if ambiguous (or missing when required=True).
    """
    if event_id:
        return event_id, False

    if transcript_path:
        inferred = infer_event_id_for_transcript(transcript_path)
        if inferred:
            return inferred, True

    manifests = discover_bench_manifests(bench_root)
    unique_ids = []
    seen_ids = set()
    for m in manifests:
        eid = m["event_id"]
        if eid not in seen_ids:
            seen_ids.add(eid)
            unique_ids.append(m)

    if len(unique_ids) > 1:
        listing = "\n".join(
            f"  - {m['event_id']} ({m['event_name'] or 'unnamed'}) -> {m['manifest_path']}"
            for m in unique_ids
        )
        raise ValueError(
            f"Multiple event_id candidates found under '{sanitize_bench_root(bench_root)}' ({len(unique_ids)}); "
            f"pass --event-id to pick one:\n{listing}"
        )
    if len(unique_ids) == 1:
        return unique_ids[0]["event_id"], True

    if required:
        raise ValueError(
            f"No scribe\\manifest.json with an event_id found under '{sanitize_bench_root(bench_root)}'. "
            f"Pass --event-id explicitly."
        )
    return None, False


def resolve_bench_clusters_dir(bench_root: str, clusters_path: Optional[str] = None) -> Tuple[str, bool]:
    """
    Returns (clusters_dir_or_file, was_auto_detected).
    Raises ValueError if missing or ambiguous.
    """
    if clusters_path:
        return clusters_path, False

    cands = discover_bench_clusters_dirs(bench_root)
    if not cands:
        raise ValueError(
            f"No saved cluster folders with .json files found under '{sanitize_bench_root(bench_root)}' "
            f"(checked scribe\\state\\clusters\\). Pass --clusters explicitly."
        )
    if len(cands) > 1:
        listing = "\n".join(f"  - {p}" for p in cands)
        raise ValueError(
            f"Multiple cluster folders found under '{sanitize_bench_root(bench_root)}' ({len(cands)}); "
            f"pass --clusters to pick one:\n{listing}"
        )
    return cands[0], True
