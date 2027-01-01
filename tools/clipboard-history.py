#!/usr/bin/env python3
"""Bridge cliphist to a Vaultlink folder without sharing cliphist's live DB."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid


HOME = Path.home()
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config"))
DATA_HOME = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share"))
STATE_HOME = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state"))
BIN_HOME = Path(os.environ.get("XDG_BIN_HOME", HOME / ".local/bin"))
SHARED = DATA_HOME / "rice-arch" / "clipboard-history"
STATE = STATE_HOME / "rice-arch" / "clipboard-history"
MAX_ITEMS_PER_DEVICE = 750
HELPER_NAME = "rice-clipboard-history"


def node_id() -> str:
    """Return a stable, non-identifying directory name for this installation."""
    machine_id = ""
    try:
        machine_id = Path("/etc/machine-id").read_text().strip()
    except OSError:
        pass
    if machine_id:
        return hashlib.sha256(machine_id.encode()).hexdigest()[:20]

    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    saved = STATE / "node-id"
    if saved.is_file():
        value = saved.read_text().strip()
        if value:
            return value
    value = uuid.uuid4().hex[:20]
    atomic_write(saved, value.encode(), 0o600)
    return value


def entry_dir() -> Path:
    return SHARED / "nodes" / node_id()


def digest_for(mime: str, payload: bytes) -> str:
    return hashlib.sha256(mime.encode("utf-8") + b"\0" + payload).hexdigest()


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".rice-clipboard-", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def load_entry(path: Path) -> dict | None:
    try:
        record = json.loads(path.read_text())
        payload = base64.b64decode(record["data"], validate=True)
        mime = record["mime"]
        if not isinstance(mime, str) or not mime:
            return None
        record["_payload"] = payload
        record["_digest"] = digest_for(mime, payload)
        record["_path"] = path
        record["timestamp"] = int(record.get("timestamp", 0))
        return record
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


def write_entry(payload: bytes, mime: str, timestamp: int | None = None) -> None:
    if not mime:
        mime = "application/octet-stream"
    digest = digest_for(mime, payload)
    record = {
        "version": 1,
        "node": node_id(),
        "host": os.uname().nodename,
        "mime": mime,
        "timestamp": int(timestamp if timestamp is not None else time.time()),
        "data": base64.b64encode(payload).decode("ascii"),
    }
    atomic_write(entry_dir() / f"{digest}.json", (json.dumps(record, separators=(",", ":")) + "\n").encode())
    prune_local_entries()


def local_entries() -> list[dict]:
    directory = entry_dir()
    if not directory.is_dir():
        return []
    records = [entry for path in directory.glob("*.json") if (entry := load_entry(path))]
    return records


def prune_local_entries() -> None:
    records = sorted(local_entries(), key=lambda entry: entry["timestamp"], reverse=True)
    for entry in records[MAX_ITEMS_PER_DEVICE:]:
        try:
            entry["_path"].unlink()
        except OSError:
            pass


def all_entries() -> list[dict]:
    directory = SHARED / "nodes"
    if not directory.is_dir():
        return []
    newest: dict[str, dict] = {}
    for path in directory.glob("*/*.json"):
        entry = load_entry(path)
        if not entry:
            continue
        digest = entry["_digest"]
        if digest not in newest or entry["timestamp"] > newest[digest]["timestamp"]:
            newest[digest] = entry
    return sorted(newest.values(), key=lambda entry: (entry["timestamp"], entry["_digest"]), reverse=True)


def preview(entry: dict) -> str:
    mime = entry["mime"]
    payload = entry["_payload"]
    if mime.startswith("text/") or mime in ("application/json", "application/xml"):
        text = payload.decode("utf-8", "replace")
        text = " ".join(text.split())
        return (text[:120] + "…") if len(text) > 120 else text
    if mime.startswith("image/"):
        return f"[imagem: {mime}]"
    return f"[conteúdo: {mime}, {len(payload)} bytes]"


def selected_entry(selection: str) -> dict:
    identifier = selection.strip().split("\t", 1)[0]
    if not identifier or any(char not in "0123456789abcdef" for char in identifier.lower()):
        raise ValueError("selecione uma linha do histórico")
    matches = [entry for entry in all_entries() if entry["_digest"].startswith(identifier.lower())]
    if not matches:
        raise ValueError("item ausente do histórico compartilhado; aguarde o Vaultlink sincronizar")
    if len(matches) > 1:
        raise ValueError("identificador ambíguo no histórico compartilhado")
    return matches[0]


def cmd_list(_args: argparse.Namespace) -> int:
    for entry in all_entries():
        print(f"{entry['_digest'][:24]}\t{preview(entry)}")
    return 0


def cmd_decode(args: argparse.Namespace) -> int:
    try:
        sys.stdout.buffer.write(selected_entry(args.selection)["_payload"])
    except ValueError as exc:
        print(f"{HELPER_NAME}: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_copy(args: argparse.Namespace) -> int:
    try:
        entry = selected_entry(args.selection)
    except ValueError as exc:
        print(f"{HELPER_NAME}: {exc}", file=sys.stderr)
        return 1
    wl_copy = shutil.which("wl-copy")
    if not wl_copy:
        print(f"{HELPER_NAME}: wl-copy não encontrado", file=sys.stderr)
        return 1
    try:
        subprocess.run([wl_copy, "--type", entry["mime"]], input=entry["_payload"], check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"{HELPER_NAME}: wl-copy falhou: {exc}", file=sys.stderr)
        return 1
    return 0


def infer_mime(payload: bytes) -> str:
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        return "image/webp"
    try:
        payload.decode("utf-8")
        return "text/plain;charset=utf-8"
    except UnicodeDecodeError:
        return "application/octet-stream"


def cmd_capture(_args: argparse.Namespace) -> int:
    payload = sys.stdin.buffer.read()
    state = os.environ.get("CLIPBOARD_STATE", "")
    cliphist = shutil.which("cliphist")
    if not cliphist:
        print(f"{HELPER_NAME}: cliphist não encontrado", file=sys.stderr)
        return 1
    try:
        subprocess.run([cliphist, "store"], input=payload, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"{HELPER_NAME}: cliphist store falhou: {exc}", file=sys.stderr)
        return 1

    if state == "sensitive":
        return 0
    if state == "clear":
        records = sorted(local_entries(), key=lambda entry: entry["timestamp"], reverse=True)
        if records:
            try:
                records[0]["_path"].unlink()
            except OSError:
                pass
        return 0
    if not payload:
        return 0
    write_entry(payload, os.environ.get("CLIPBOARD_TYPE") or infer_mime(payload))
    return 0


def decode_local(cliphist: str, identifier: str) -> bytes:
    result = subprocess.run(
        [cliphist, "decode"],
        input=f"{identifier}\n".encode(),
        stdout=subprocess.PIPE,
        check=True,
    )
    return result.stdout


def import_local() -> int:
    marker = STATE / "local-history-imported"
    if marker.exists():
        return 0
    cliphist = shutil.which("cliphist")
    if not cliphist:
        print(f"{HELPER_NAME}: cliphist não encontrado; histórico local não importado", file=sys.stderr)
        return 1

    try:
        result = subprocess.run(
            [cliphist, "list", "-fields", "id,mime,timestamp"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        rows = [line.split("\t") for line in result.stdout.splitlines() if line]
    except (OSError, subprocess.CalledProcessError):
        try:
            result = subprocess.run([cliphist, "list"], text=True, stdout=subprocess.PIPE, check=True)
            rows = []
            for line in result.stdout.splitlines():
                identifier = line.split("\t", 1)[0]
                if identifier.isdecimal():
                    rows.append([identifier, "", ""])
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"{HELPER_NAME}: não foi possível ler o histórico local: {exc}", file=sys.stderr)
            return 1

    imported = 0
    now = int(time.time())
    for index, fields in enumerate(rows):
        identifier = fields[0].strip() if fields else ""
        if not identifier.isdecimal():
            continue
        try:
            payload = decode_local(cliphist, identifier)
        except (OSError, subprocess.CalledProcessError):
            continue
        mime = fields[1].strip() if len(fields) > 1 else ""
        timestamp = fields[2].strip() if len(fields) > 2 else ""
        write_entry(payload, mime or infer_mime(payload), int(timestamp) if timestamp.isdecimal() else now - index)
        imported += 1

    atomic_write(marker, f"imported={imported}\ncompleted={int(time.time())}\n".encode(), 0o600)
    print(f"{HELPER_NAME}: importadas {imported} entradas locais")
    return 0


def config_replacements() -> dict[str, list[tuple[str, str]]]:
    return {
        "hypr/modules/session.lua": [
            (
                'hl.exec_cmd("command -v cliphist >/dev/null && exec wl-paste --watch cliphist store")',
                'hl.exec_cmd([[helper="${XDG_BIN_HOME:-$HOME/.local/bin}/rice-clipboard-history"\n'
                '\t\tif [ -x "$helper" ]; then exec wl-paste --watch "$helper" capture; fi\n'
                '\t\tcommand -v cliphist >/dev/null && exec wl-paste --watch cliphist store]])',
            )
        ],
        "hypr/modules/bindings.lua": [
            (
                '''-- Escolhe um item e o coloca na área de transferência para colar com Ctrl + V.\n'''
                '''command(\n\t"SUPER + V",\n\t[[\n    selection=$(cliphist list | rofi -dmenu -i -no-custom -p 'Histórico de cópia') &&\n'''
                '''    [ -n "$selection" ] && printf '%s\\n' "$selection" | cliphist decode | wl-copy\n]],\n\t"Histórico de cópia"\n)''',
                '''-- Escolhe um item do histórico compartilhado e mantém seu tipo MIME.\n'''
                '''command(\n\t"SUPER + V",\n\t[[\n    helper="${XDG_BIN_HOME:-$HOME/.local/bin}/rice-clipboard-history"\n'''
                '''    [ -x "$helper" ] || exit 0\n'''
                '''    selection=$("$helper" list | rofi -dmenu -i -no-custom -p 'Histórico de cópia') || exit 0\n'''
                '''    [ -n "$selection" ] && "$helper" copy "$selection"\n]],\n\t"Histórico de cópia"\n)''',
            )
        ],
        "sway/scripts/start-session.sh": [
            (
                "wl-paste --watch cliphist store & pids+=(\"$!\")",
                'helper="${XDG_BIN_HOME:-$HOME/.local/bin}/rice-clipboard-history"\n'
                'if [[ -x $helper ]]; then\n'
                '    wl-paste --watch "$helper" capture & pids+=("$!")\n'
                'else\n'
                '    wl-paste --watch cliphist store & pids+=("$!")\n'
                'fi',
            )
        ],
        "sway/scripts/action.sh": [
            (
                '''    clipboard)\n'''
                '''        selection=$(cliphist list | rofi -config "$root/rofi/config.rasi" -dmenu -i -no-custom -p 'Histórico de cópia') || exit 0\n'''
                '''        [[ -n $selection ]] || exit 0\n'''
                '''        printf '%s\\n' "$selection" | cliphist decode | wl-copy ;;''',
                '''    clipboard)\n'''
                '''        helper="${XDG_BIN_HOME:-$HOME/.local/bin}/rice-clipboard-history"\n'''
                '''        [[ -x $helper ]] || exit 0\n'''
                '''        selection=$("$helper" list | rofi -config "$root/rofi/config.rasi" -dmenu -i -no-custom -p 'Histórico de cópia') || exit 0\n'''
                '''        [[ -n $selection ]] || exit 0\n'''
                '''        "$helper" copy "$selection" ;;''',
            )
        ],
    }


def selected_sessions(desktop: str) -> list[str]:
    if desktop == "both":
        return ["hypr", "sway"]
    if desktop == "hyprland":
        return ["hypr"]
    if desktop == "sway":
        return ["sway"]
    result = []
    if (CONFIG_HOME / "hypr/hyprland.lua").is_file():
        result.append("hypr")
    if (CONFIG_HOME / "sway/config").is_file() or os.environ.get("SWAYSOCK"):
        result.append("sway")
    return result or ["hypr"]


def patch_config(relative: str, replacements: list[tuple[str, str]]) -> None:
    path = CONFIG_HOME / relative
    if not path.exists():
        return
    target = path.resolve()
    try:
        original = target.read_text()
    except OSError as exc:
        raise RuntimeError(f"não foi possível ler {path}: {exc}") from exc
    updated = original
    for old, new in replacements:
        updated = updated.replace(old, new)
    if updated == original:
        if "rice-clipboard-history" not in original and "cliphist" in original:
            raise RuntimeError(f"comando de clipboard não reconhecido em {path}; ajuste local preservado")
        return

    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = STATE / "config-backups" / relative.replace("/", "__")
    if not backup.exists():
        atomic_write(backup, original.encode(), stat.S_IMODE(target.stat().st_mode))
    mode = stat.S_IMODE(target.stat().st_mode)
    fd, temporary = tempfile.mkstemp(prefix=".rice-clipboard-config-", dir=target.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as stream:
            stream.write(updated)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    print(f"{HELPER_NAME}: atualizado {path}")


def ensure_vaultlink_share() -> int:
    vaultlink = shutil.which("vaultlink")
    if not vaultlink:
        print(f"{HELPER_NAME}: Vaultlink não encontrado; integração local instalada, compartilhamento pendente")
        return 0
    share_path = str(SHARED.resolve())
    try:
        result = subprocess.run([vaultlink, "share", "list"], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"{HELPER_NAME}: não foi possível consultar vaultlink share list: {exc}", file=sys.stderr)
        return 1
    for line in result.stdout.splitlines():
        fields = line.split("\t", 1)
        if len(fields) == 2:
            try:
                if str(Path(fields[1]).expanduser().resolve()) == share_path:
                    print(f"{HELPER_NAME}: pasta já compartilhada pelo Vaultlink: {share_path}")
                    return 0
            except OSError:
                continue
    try:
        subprocess.run([vaultlink, "share", "add", share_path, "--label", "clipboard-history"], check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"{HELPER_NAME}: não foi possível adicionar a pasta ao Vaultlink: {exc}", file=sys.stderr)
        return 1
    return 0


def process_args(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return [part.decode(errors="replace") for part in raw.split(b"\0") if part]
    except OSError:
        return None


def refresh_live_session(selected: list[str], helper_path: Path) -> None:
    if not os.environ.get("WAYLAND_DISPLAY") or not shutil.which("wl-paste"):
        print(f"{HELPER_NAME}: sessão Wayland não encontrada; o watcher será ativado no próximo login")
        return
    active = "sway" if os.environ.get("SWAYSOCK") else "hypr" if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") else ""
    if active not in selected:
        return

    legacy: list[int] = []
    managed: list[int] = []
    proc = Path("/proc")
    for item in proc.iterdir():
        if not item.name.isdecimal():
            continue
        try:
            if item.stat().st_uid != os.getuid():
                continue
        except OSError:
            continue
        args = process_args(int(item.name))
        if not args or Path(args[0]).name != "wl-paste":
            continue
        if args[1:] == ["--watch", "cliphist", "store"]:
            legacy.append(int(item.name))
        elif len(args) >= 4 and args[1] == "--watch" and str(helper_path) in args and "capture" in args:
            managed.append(int(item.name))

    for pid in legacy + managed:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    if active == "sway" and shutil.which("swaymsg"):
        subprocess.run(["swaymsg", "reload"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    elif active == "hypr" and shutil.which("hyprctl"):
        subprocess.run(["hyprctl", "reload"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    # Hyprland may start its configured watcher on reload; let it appear before
    # starting one here. Sway's session lock prevents a second startup script.
    time.sleep(0.15)
    has_watcher = False
    for item in proc.iterdir():
        if not item.name.isdecimal():
            continue
        try:
            if item.stat().st_uid != os.getuid():
                continue
        except OSError:
            continue
        args = process_args(int(item.name))
        if args and Path(args[0]).name == "wl-paste" and len(args) >= 4 and args[1] == "--watch" and str(helper_path) in args and "capture" in args:
            has_watcher = True
            break
    if not has_watcher:
        try:
            subprocess.Popen(
                [shutil.which("wl-paste") or "wl-paste", "--watch", str(helper_path), "capture"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=os.environ.copy(),
                start_new_session=True,
            )
        except OSError as exc:
            print(f"{HELPER_NAME}: não foi possível iniciar o watcher: {exc}", file=sys.stderr)
            return
    print(f"{HELPER_NAME}: histórico compartilhado ativo nesta sessão")


def install(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    source = repo / "tools/clipboard-history.py"
    if not source.is_file():
        print(f"{HELPER_NAME}: helper ausente no repositório: {source}", file=sys.stderr)
        return 1
    BIN_HOME.mkdir(parents=True, exist_ok=True)
    target = BIN_HOME / HELPER_NAME
    content = source.read_bytes()
    if not target.is_file() or target.read_bytes() != content:
        atomic_write(target, content, 0o755)
        target.chmod(0o755)
        print(f"{HELPER_NAME}: instalado em {target}")

    selected = selected_sessions(args.desktop)
    replacements = config_replacements()
    try:
        for relative, items in replacements.items():
            profile = "sway" if relative.startswith("sway/") else "hypr"
            if profile in selected:
                patch_config(relative, items)
    except RuntimeError as exc:
        print(f"{HELPER_NAME}: {exc}", file=sys.stderr)
        return 1

    SHARED.mkdir(parents=True, exist_ok=True, mode=0o700)
    if ensure_vaultlink_share() != 0:
        return 1
    if import_local() != 0:
        return 1
    refresh_live_session(selected, target)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("list", help="lista o histórico combinado")
    decode = subparsers.add_parser("decode", help="escreve o item selecionado em stdout")
    decode.add_argument("selection")
    copy = subparsers.add_parser("copy", help="copia o item selecionado preservando o MIME")
    copy.add_argument("selection")
    subparsers.add_parser("capture", help="recebe dados de wl-paste --watch")
    setup = subparsers.add_parser("install", help="instala helper, integra a sessão e adiciona o share Vaultlink")
    setup.add_argument("--repo", required=True)
    setup.add_argument("--desktop", choices=("auto", "hyprland", "sway", "both"), default="auto")
    args = parser.parse_args()
    if args.command == "list":
        return cmd_list(args)
    if args.command == "decode":
        return cmd_decode(args)
    if args.command == "copy":
        return cmd_copy(args)
    if args.command == "capture":
        return cmd_capture(args)
    return install(args)


if __name__ == "__main__":
    raise SystemExit(main())
