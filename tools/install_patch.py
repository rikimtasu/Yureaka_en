#!/usr/bin/env python3
"""Install the full English patch into a clean game copy, or refuse to.

Why this exists: the patch is delivered through two independent paths.

  * ``csv.pac`` / ``patch.pac`` are plain archive replacements the engine
    loads directly (TIPS cards, ``SYSTEM.INI``, UI graphics).
  * Main dialogue + speaker names are **not** in any ``.pac``. They live in
    ``yureaka_en.dat`` and only reach the screen if the ``version.dll``
    proxy hook detours ``yureaka.exe``'s TEXT.DAT reader (RVA ``0x589f0``).

Copying just the ``.pac`` files therefore produces the classic half-install:
English TIPS/interface, Japanese main text, and no error anywhere (the hook
falls through to the original text by design). This installer makes that
outcome impossible:

  1. It validates the *source* dist before touching the game folder:
     required files present, ``yureaka_en.dat`` parses as a complete
     ``YUR1`` overlay (entry count + SHA-256 checked against the build
     manifest), ``version.dll`` is an x86 PE, the PACs contain the expected
     members, and ``yureaka_en.ini`` has the text overlay enabled.
     A ``dist_smoke`` directory (partial smoke-test artifact, tiny overlay)
     is rejected by name and by entry count, even if renamed.
  2. It validates the *target* clean copy: ``yureaka.exe`` must be the x86
     build whose TEXT.DAT-reader prologue the hook expects, and every
     overlay offset must land on a real entry boundary in the target's
     ``data.pac`` TEXT.DAT — i.e. the detour is guaranteed to hit.
  3. It backs up whatever it overwrites, installs all files (never touching
     ``data.pac``), then re-hashes the installed files and re-parses the
     installed overlay/PACs to prove the install is complete.

Usage:
    python tools/install_patch.py --game-dir "D:\\Games\\紅月ゆれる恋あかり"
    python tools/install_patch.py --game-dir "..." --dry-run
"""
from __future__ import annotations

import argparse
import configparser
import datetime
import hashlib
import json
import os
import pathlib
import shutil
import struct
import sys

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
WORKSPACE = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from softpal_pac import read_pac2_index, read_pac2_member  # noqa: E402

# Entry count of the complete translation (27,958 messages + 19,359 names).
# Used only when no build manifest/report is available to cross-check.
FULL_OVERLAY_MIN_ENTRIES = 47317
FULL_PATCH_PAC_MIN_ENTRIES = 322  # 210 TIPS cards + 111 UI + original EV102BA.PGD

DIST_FILES = ("version.dll", "yureaka_en.dat", "yureaka_en.ini", "csv.pac", "patch.pac")
BACKUP_FILES = DIST_FILES + ("en_fonts",)

# yureaka.exe!0x589f0 prologue the version.dll detour verifies before patching:
#   push ebp; mov ebp,esp; push esi; mov esi,[ebp+8]
EXPECTED_READER_PROLOGUE = bytes.fromhex("558bec568b7508")
READER_RVA = 0x589F0

PE_MACHINE_X86 = 0x014C


class InstallError(Exception):
    """Fatal validation/install failure; game folder left untouched if pre-copy."""


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_pe(path: pathlib.Path) -> tuple[int, bytes]:
    """Return (machine, file bytes) for a PE image, raising InstallError if invalid."""
    data = path.read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise InstallError(f"{path}: not a PE file (missing MZ header)")
    e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
    if data[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
        raise InstallError(f"{path}: not a PE file (missing PE signature)")
    machine = struct.unpack_from("<H", data, e_lfanew + 4)[0]
    return machine, data


def pe_bytes_at_rva(data: bytes, path: pathlib.Path, rva: int, size: int) -> bytes:
    """Map an RVA to file bytes via section headers (headers map 1:1 below first section)."""
    e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
    n_sections = struct.unpack_from("<H", data, e_lfanew + 6)[0]
    opt_size = struct.unpack_from("<H", data, e_lfanew + 20)[0]
    sec_off = e_lfanew + 24 + opt_size
    for i in range(n_sections):
        off = sec_off + i * 40
        vsize, vaddr, raw_size, raw_ptr = struct.unpack_from("<IIII", data, off + 8)
        span = max(vsize, raw_size)
        if vaddr <= rva < vaddr + span:
            file_off = raw_ptr + (rva - vaddr)
            return data[file_off : file_off + size]
    if rva < 0x1000:  # still inside the header region
        return data[rva : rva + size]
    raise InstallError(f"{path}: RVA {rva:#x} is not mapped by any section")


def parse_overlay(path: pathlib.Path) -> list[tuple[int, int]]:
    """Parse + fully validate a YUR1 overlay; return [(orig_abs_off, text_id), ...]."""
    blob = path.read_bytes()
    if len(blob) < 16:
        raise InstallError(f"{path}: too small to be a YUR1 overlay ({len(blob)} bytes)")
    magic, version, count, pool_off = struct.unpack_from("<4sIII", blob, 0)
    if magic != b"YUR1" or version != 1:
        raise InstallError(f"{path}: bad overlay magic/version ({magic!r}/{version}), expected YUR1 v1")
    if pool_off != 16 + count * 16 or pool_off > len(blob):
        raise InstallError(f"{path}: corrupt overlay pool offset {pool_off} for {count} entries")
    entries: list[tuple[int, int]] = []
    prev_off = -1
    for i in range(count):
        orig_off, text_id, str_off, str_len = struct.unpack_from("<IIII", blob, 16 + i * 16)
        if orig_off <= prev_off:
            raise InstallError(f"{path}: overlay entries not strictly sorted at index {i}")
        prev_off = orig_off
        start, end = pool_off + str_off, pool_off + str_off + str_len
        if end >= len(blob) or blob[end] != 0:
            raise InstallError(f"{path}: overlay entry text_id={text_id} missing NUL terminator")
        raw = blob[start:end]
        if b"\x00" in raw:
            raise InstallError(f"{path}: overlay entry text_id={text_id} contains a NUL byte")
        raw.decode("cp932", errors="strict")  # raises UnicodeDecodeError if corrupt
        entries.append((orig_off, text_id))
    return entries


def text_dat_offset_map(data_pac: pathlib.Path) -> dict[int, int]:
    """Return {orig_abs_offset: text_id} for every entry of data.pac's TEXT.DAT."""
    dec = read_pac2_member(data_pac, "TEXT.DAT", decrypt=True)
    if not dec.startswith(b"$TEXT_LIST__") or len(dec) < 16:
        raise InstallError(f"{data_pac}: TEXT.DAT member has an invalid header")
    off_to_tid: dict[int, int] = {}
    pos = 16
    while pos + 4 <= len(dec):
        tid = struct.unpack_from("<I", dec, pos)[0]
        off_to_tid[pos] = tid
        pos = dec.index(b"\x00", pos + 4) + 1
    if pos != len(dec):
        raise InstallError(f"{data_pac}: TEXT.DAT parse did not consume the whole table")
    return off_to_tid


def load_ini(path: pathlib.Path) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser(interpolation=None)
    if not cfg.read(path, encoding="utf-8-sig"):
        raise InstallError(f"{path}: cannot read INI")
    return cfg


def expected_from_manifest(dist_dir: pathlib.Path, workspace: pathlib.Path) -> dict | None:
    """Authoritative build expectations from dist/patch_manifest.json, else the
    workspace build-report (only when it describes this exact dist folder)."""
    manifest = dist_dir / "patch_manifest.json"
    if manifest.exists():
        return json.loads(manifest.read_text(encoding="utf-8"))
    report = workspace / "work" / "reports" / "build-report.json"
    if report.exists():
        data = json.loads(report.read_text(encoding="utf-8"))
        if pathlib.Path(data.get("dist_dir", "")).resolve() == dist_dir.resolve():
            return {
                "overlay": data.get("overlay"),
                "csv_pac": data.get("csv_pac"),
                "patch_pac": data.get("patch_pac"),
            }
    return None


def check_expected(label: str, path: pathlib.Path, expected: dict, errors: list[str]) -> None:
    sha = sha256_file(path)
    if expected.get("sha256") and sha != expected["sha256"]:
        errors.append(f"{label}: SHA-256 mismatch (dist is stale/corrupt vs its build manifest)")
    if expected.get("entries") is not None:
        count = len(read_pac2_index(path)) if label.endswith(".pac") else None
        if count is not None and count != int(expected["entries"]):
            errors.append(f"{label}: {count} PAC entries, manifest expects {expected['entries']}")


def validate_dist(dist_dir: pathlib.Path, workspace: pathlib.Path) -> dict:
    """Validate the source patch. Any problem here is fatal and never forceable."""
    errors: list[str] = []
    dist_dir = dist_dir.resolve()

    if "dist_smoke" in {p.lower() for p in dist_dir.parts}:
        errors.append(
            f"refusing to install from {dist_dir}: 'dist_smoke' is a partial smoke-test "
            "artifact, not the full patch. Build/install from dist/ instead."
        )
    if not dist_dir.is_dir():
        errors.append(f"dist directory not found: {dist_dir}")
        raise InstallError("\n".join(errors))

    for name in DIST_FILES:
        f = dist_dir / name
        if not f.is_file() or f.stat().st_size == 0:
            errors.append(f"dist is incomplete: missing/empty {name} in {dist_dir}")
    fonts_dir = dist_dir / "en_fonts"
    font_files = sorted(fonts_dir.glob("*.ttf")) if fonts_dir.is_dir() else []
    if not font_files:
        errors.append(f"dist is incomplete: no TTF fonts under {fonts_dir}")

    expected = expected_from_manifest(dist_dir, workspace)
    overlay_entries: list[tuple[int, int]] = []

    dat = dist_dir / "yureaka_en.dat"
    if dat.is_file() and dat.stat().st_size > 0:
        try:
            overlay_entries = parse_overlay(dat)
        except Exception as exc:  # UnicodeDecodeError, struct.error, InstallError...
            errors.append(f"yureaka_en.dat is not a valid full overlay: {exc}")
        exp = (expected or {}).get("overlay") if expected else None
        if exp and exp.get("entries") is not None and len(overlay_entries) != int(exp["entries"]):
            errors.append(
                f"yureaka_en.dat has {len(overlay_entries)} entries, build manifest expects "
                f"{exp['entries']} — this is a partial/smoke overlay, refusing to install it"
            )
        if exp and exp.get("sha256") and sha256_file(dat) != exp["sha256"]:
            errors.append("yureaka_en.dat SHA-256 does not match its build manifest (stale/corrupt dist)")
        # Absolute floor, independent of any manifest: a partial build (or a
        # hand-crafted manifest describing one) can never pass as "full".
        if len(overlay_entries) < FULL_OVERLAY_MIN_ENTRIES:
            errors.append(
                f"yureaka_en.dat has only {len(overlay_entries)} entries "
                f"(full patch needs >= {FULL_OVERLAY_MIN_ENTRIES}) — partial/smoke overlay, refusing"
            )

    dll = dist_dir / "version.dll"
    if dll.is_file() and dll.stat().st_size > 0:
        try:
            machine, _ = parse_pe(dll)
            if machine != PE_MACHINE_X86:
                errors.append(f"version.dll is not x86 (machine {machine:#x}); the 32-bit game cannot load it")
            exp_dll = (expected or {}).get("version_dll") if expected else None
            if exp_dll and exp_dll.get("sha256") and sha256_file(dll) != exp_dll["sha256"]:
                errors.append("version.dll SHA-256 does not match its build manifest (stale/corrupt dist)")
        except InstallError as exc:
            errors.append(str(exc))

    ini_path = dist_dir / "yureaka_en.ini"
    if ini_path.is_file():
        try:
            cfg = load_ini(ini_path)
            if cfg.getint("General", "Enable", fallback=0) != 1:
                errors.append("yureaka_en.ini: [General] Enable must be 1")
            if cfg.getint("General", "EnableTextOverlay", fallback=0) != 1:
                errors.append(
                    "yureaka_en.ini: [General] EnableTextOverlay must be 1 "
                    "(otherwise main dialogue stays Japanese)"
                )
            if cfg.get("General", "TextOverlayFile", fallback="").strip() != "yureaka_en.dat":
                errors.append("yureaka_en.ini: [General] TextOverlayFile must be yureaka_en.dat")
            font_file = cfg.get("Font", "FontFile", fallback="").strip().replace("\\", "/")
            if font_file and not (dist_dir / font_file).is_file():
                errors.append(f"yureaka_en.ini: FontFile {font_file!r} not found in dist")
        except InstallError as exc:
            errors.append(str(exc))
        except configparser.Error as exc:
            errors.append(f"yureaka_en.ini: unparsable ({exc})")

    csv_pac, patch_pac = dist_dir / "csv.pac", dist_dir / "patch.pac"
    if csv_pac.is_file() and csv_pac.stat().st_size > 0:
        try:
            names = {e.name.upper() for e in read_pac2_index(csv_pac)}
            for required in ("SYSTEM.INI", "TIPS.CSV"):
                if required not in names:
                    errors.append(f"csv.pac is missing {required}")
            if expected and expected.get("csv_pac"):
                check_expected("csv.pac", csv_pac, expected["csv_pac"], errors)
        except Exception as exc:
            errors.append(f"csv.pac is unreadable: {exc}")
    if patch_pac.is_file() and patch_pac.stat().st_size > 0:
        try:
            entries = read_pac2_index(patch_pac)
            names = {e.name.upper() for e in entries}
            if "TIPS0000B.PGD" not in names:
                errors.append("patch.pac has no localized TIPS cards (TIPS0000B.PGD missing)")
            count = len(entries)
            exp_patch = (expected or {}).get("patch_pac") if expected else None
            if exp_patch and exp_patch.get("entries") is not None and count != int(exp_patch["entries"]):
                errors.append(f"patch.pac has {count} entries, manifest expects {exp_patch['entries']}")
            if count < FULL_PATCH_PAC_MIN_ENTRIES:
                errors.append(f"patch.pac has only {count} entries (full patch needs >= {FULL_PATCH_PAC_MIN_ENTRIES})")
            if exp_patch:
                check_expected("patch.pac", patch_pac, exp_patch, errors)
        except Exception as exc:
            errors.append(f"patch.pac is unreadable: {exc}")

    if (dist_dir / "data.pac").exists():
        errors.append(
            "dist contains a data.pac — the full patch never ships one (original data.pac stays "
            "untouched); this dist is stale/wrong, refusing to install it"
        )

    if errors:
        raise InstallError("Dist validation failed; nothing was installed:\n  - " + "\n  - ".join(errors))
    return {
        "overlay_entries": len(overlay_entries),
        "overlay": overlay_entries,
        "fonts": [p.name for p in font_files],
        "manifest": expected is not None,
    }


def validate_game_dir(game_dir: pathlib.Path, dist_dir: pathlib.Path, overlay: list[tuple[int, int]]) -> list[str]:
    """Validate the target clean copy. Returns warnings (problems are InstallError)."""
    game_dir = game_dir.resolve()
    dist_dir = dist_dir.resolve()
    if not game_dir.is_dir():
        raise InstallError(f"game directory not found: {game_dir}")
    if game_dir == dist_dir or game_dir.is_relative_to(dist_dir) or dist_dir.is_relative_to(game_dir):
        raise InstallError("game dir and dist dir overlap; refusing (would install onto itself)")

    warnings: list[str] = []
    exe = game_dir / "yureaka.exe"
    if not exe.is_file():
        raise InstallError(
            f"yureaka.exe not found in {game_dir} — this is not the game folder; "
            "the patch files must sit directly beside yureaka.exe"
        )
    machine = parse_pe(exe)[0]
    if machine != PE_MACHINE_X86:
        warnings.append(f"yureaka.exe is not x86 (machine {machine:#x}); the x86 version.dll hook cannot load")
    else:
        prologue = pe_bytes_at_rva(parse_pe(exe)[1], exe, READER_RVA, len(EXPECTED_READER_PROLOGUE))
        if prologue != EXPECTED_READER_PROLOGUE:
            warnings.append(
                f"yureaka.exe TEXT.DAT reader at RVA {READER_RVA:#x} has unexpected bytes "
                f"({prologue.hex(' ')}, expected {EXPECTED_READER_PROLOGUE.hex(' ')}); "
                "the version.dll detour will refuse to install and main text will stay Japanese"
            )

    for name in ("data.pac", "csv.pac", "patch.pac"):
        if not (game_dir / name).is_file():
            raise InstallError(f"{game_dir / name} not found — incomplete clean game copy")

    # Every overlay offset must be a real TEXT.DAT entry boundary in *this* data.pac,
    # with the same text_id — otherwise the runtime detour misses and falls back to Japanese.
    off_to_tid = text_dat_offset_map(game_dir / "data.pac")
    mismatches = [(off, tid) for off, tid in overlay if off_to_tid.get(off) != tid]
    if mismatches:
        off, tid = mismatches[0]
        warnings.append(
            f"{len(mismatches)}/{len(overlay)} overlay entries do not match this data.pac's "
            f"TEXT.DAT (first: offset {off:#x} text_id {tid}); this looks like a different "
            "game edition — affected dialogue will stay Japanese"
        )
    return warnings


def backup_existing(game_dir: pathlib.Path, stamp: str) -> pathlib.Path:
    backup = game_dir / f"patch_backup_{stamp}"
    suffix = 1
    while backup.exists():
        suffix += 1
        backup = game_dir / f"patch_backup_{stamp}_{suffix}"
    backup.mkdir(parents=False)
    backed_up: list[str] = []
    for name in BACKUP_FILES:
        src = game_dir / name
        if src.is_file():
            shutil.copy2(src, backup / name)
            backed_up.append(name)
        elif src.is_dir() and name == "en_fonts":
            shutil.copytree(src, backup / name)
            backed_up.append(name)
    return backup


def copy_file_atomic(src: pathlib.Path, dst: pathlib.Path) -> None:
    tmp = dst.with_name(dst.name + ".install-tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def install(game_dir: pathlib.Path, dist_dir: pathlib.Path) -> pathlib.Path:
    game_dir, dist_dir = game_dir.resolve(), dist_dir.resolve()
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = backup_existing(game_dir, stamp)
    for name in DIST_FILES:
        copy_file_atomic(dist_dir / name, game_dir / name)
    fonts_dst = game_dir / "en_fonts"
    fonts_dst.mkdir(parents=True, exist_ok=True)
    for font in sorted((dist_dir / "en_fonts").glob("*.ttf")):
        copy_file_atomic(font, fonts_dst / font.name)
    return backup


def verify_installed(game_dir: pathlib.Path, dist_dir: pathlib.Path, data_pac_sha_before: str) -> dict:
    """Post-install proof: installed files hash-match dist and re-parse cleanly."""
    game_dir, dist_dir = game_dir.resolve(), dist_dir.resolve()
    errors: list[str] = []
    hashes: dict[str, str] = {}
    for name in DIST_FILES:
        dst, src = game_dir / name, dist_dir / name
        if not dst.is_file():
            errors.append(f"installed file missing: {name}")
            continue
        hashes[name] = sha256_file(dst)
        if hashes[name] != sha256_file(src):
            errors.append(f"installed {name} does not hash-match dist")
    for font in sorted((dist_dir / "en_fonts").glob("*.ttf")):
        dst = game_dir / "en_fonts" / font.name
        if not dst.is_file() or sha256_file(dst) != sha256_file(font):
            errors.append(f"installed font mismatch: en_fonts/{font.name}")

    installed_overlay = parse_overlay(game_dir / "yureaka_en.dat") if (game_dir / "yureaka_en.dat").is_file() else []
    if len(installed_overlay) != len(parse_overlay(dist_dir / "yureaka_en.dat")):
        errors.append("installed yureaka_en.dat entry count differs from dist")

    cfg = load_ini(game_dir / "yureaka_en.ini")
    if cfg.getint("General", "EnableTextOverlay", fallback=0) != 1:
        errors.append("installed yureaka_en.ini does not enable the text overlay")

    if sha256_file(game_dir / "data.pac") != data_pac_sha_before:
        errors.append("data.pac changed during install (must stay untouched)")

    if errors:
        raise InstallError("Post-install verification FAILED:\n  - " + "\n  - ".join(errors))
    return {
        "ok": True,
        "overlay_entries": len(installed_overlay),
        "files": hashes,
        "data_pac_unchanged_sha256": data_pac_sha_before,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--game-dir", type=pathlib.Path, required=True,
                    help="clean game folder containing yureaka.exe (patch installs beside it)")
    ap.add_argument("--dist-dir", type=pathlib.Path, default=WORKSPACE / "dist",
                    help="built full patch folder (default: <workspace>/dist; dist_smoke is refused)")
    ap.add_argument("--workspace", type=pathlib.Path, default=WORKSPACE)
    ap.add_argument("--dry-run", action="store_true", help="validate and print the plan, change nothing")
    ap.add_argument("--force", action="store_true",
                    help="proceed despite exe/data.pac mismatch warnings (NEVER overrides an "
                         "incomplete/smoke dist — affected dialogue may stay Japanese)")
    args = ap.parse_args(argv)

    try:
        dist_info = validate_dist(args.dist_dir, args.workspace)
        warnings = validate_game_dir(args.game_dir, args.dist_dir, dist_info["overlay"])
        for w in warnings:
            print(f"WARNING: {w}", file=sys.stderr)
        if warnings and not args.force:
            raise InstallError(
                "Target validation failed (see WARNINGs above); nothing was installed. "
                "Use --force only if you understand affected main text may stay Japanese."
            )

        game_dir, dist_dir = args.game_dir.resolve(), args.dist_dir.resolve()
        data_pac_sha = sha256_file(game_dir / "data.pac")
        plan = {
            "game_dir": str(game_dir),
            "dist_dir": str(dist_dir),
            "overlay_entries": dist_info["overlay_entries"],
            "fonts": dist_info["fonts"],
            "files_to_install": list(DIST_FILES) + [f"en_fonts/{f}" for f in dist_info["fonts"]],
            "data_pac_untouched_sha256": data_pac_sha,
            "warnings": warnings,
        }
        if args.dry_run:
            print(json.dumps({**plan, "dry_run": True}, indent=2, ensure_ascii=False))
            print("DRY RUN OK: dist and clean copy validated; nothing changed.", file=sys.stderr)
            return 0

        backup = install(game_dir, dist_dir)
        verification = verify_installed(game_dir, dist_dir, data_pac_sha)
        report = {**plan, "backup_dir": str(backup), "verification": verification}
        report_path = backup / "install-report.json"
        report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps(report, indent=2, ensure_ascii=False))
        print(
            f"INSTALL OK: full English patch ({verification['overlay_entries']} overlay entries) "
            f"installed into {game_dir}; previous files backed up to {backup}",
            file=sys.stderr,
        )
        return 0
    except InstallError as exc:
        print(f"INSTALL REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
