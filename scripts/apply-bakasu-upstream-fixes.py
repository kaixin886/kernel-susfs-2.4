#!/usr/bin/env python3
"""Apply and statically verify selected BakaSU fixes for odin Linux 5.4.

Run only against the freshly checked-out BakaSU KernelSU source tree:
    python3 scripts/apply-bakasu-upstream-fixes.py --source <kernel>/KernelSU
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

BAKASU_REF = "55f3dcb11a0ce5b8aad3cb9763b200fe52efe218"
MANAGER_FIX_PATH = "manager/app/src/main/java/org/bakasu/bakasu/ui/webui/WebViewInterface.kt"
PATCH_ROOT = Path(__file__).resolve().parent / "patches" / "bakasu"
PATCHES = (
    (
        "57fcf098-file-reference.patch",
        "63a8956ed6875720129102a453974b88d34e7359bfb8263281dba7f7a4f5195d",
        {"kernel/infra/file_wrapper.c"},
    ),
    (
        "d8d96fca-hot-path-logs.patch",
        "4a0d3e6e5990765b4a8675b28fc2eb6b0ec224fbf2173999bae7d97de85ce0c5",
        {
            "kernel/hook/arm64/patch_memory.c",
            "kernel/hook/syscall_event_bridge.c",
            "kernel/hook/tp_marker.c",
            "kernel/hook/x86_64/patch_memory.c",
            "kernel/policy/allowlist.c",
            "kernel/policy/allowlist.h",
            "kernel/runtime/ksud_integration.c",
            "kernel/supercall/dispatch.c",
        },
    ),
    (
        "odin-5.4-arm64-compat.patch",
        "35647285553a3e28a675933e3fbf816b40afc3f990684f6cc549c604e778a7a4",
        {"kernel/hook/arm64/patch_memory.c"},
    ),
)


def fail(message: str) -> None:
    raise SystemExit(f"FAIL: {message}")


def git(source: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(source), *args],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode:
        fail(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def function_body(source: str, name: str) -> str:
    """Return a C function body while ignoring braces in comments/strings."""
    for match in re.finditer(rf"\b{re.escape(name)}\s*\(", source):
        opening_paren = source.find("(", match.start())
        closing_paren = source.find(")", opening_paren + 1)
        if closing_paren < 0:
            continue
        opening_brace = closing_paren + 1
        while opening_brace < len(source):
            while opening_brace < len(source) and source[opening_brace].isspace():
                opening_brace += 1
            if opening_brace >= len(source) or source[opening_brace] != "#":
                break
            directive_end = source.find("\n", opening_brace)
            if directive_end < 0:
                opening_brace = len(source)
                break
            opening_brace = directive_end + 1
        if opening_brace >= len(source) or source[opening_brace] != "{":
            continue

        depth = 0
        state = "code"
        i = opening_brace
        while i < len(source):
            char = source[i]
            nxt = source[i + 1] if i + 1 < len(source) else ""
            if state == "line_comment":
                if char == "\n":
                    state = "code"
            elif state == "block_comment":
                if char == "*" and nxt == "/":
                    state = "code"
                    i += 1
            elif state in ("string", "char"):
                if char == "\\":
                    i += 1
                elif (state == "string" and char == '"') or (
                    state == "char" and char == "'"
                ):
                    state = "code"
            else:
                if char == "/" and nxt == "/":
                    state = "line_comment"
                    i += 1
                elif char == "/" and nxt == "*":
                    state = "block_comment"
                    i += 1
                elif char == '"':
                    state = "string"
                elif char == "'":
                    state = "char"
                elif char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        return source[opening_brace + 1 : i]
            i += 1
    fail(f"could not find a function definition for {name}()")


def patch_paths(patch: str) -> set[str]:
    paths: set[str] = set()
    for line in patch.splitlines():
        if not line.startswith("diff --git "):
            continue
        fields = line.split()
        if len(fields) != 4 or not fields[2].startswith("a/") or not fields[3].startswith("b/"):
            fail(f"unrecognized git diff header: {line}")
        old_path = fields[2][2:]
        new_path = fields[3][2:]
        if old_path != new_path:
            fail(f"rename or copy is not allowed in backport patch: {line}")
        paths.add(new_path)
    return paths


def check_result(source: Path, expected_paths: set[str]) -> None:
    wrapper_path = source / "kernel/infra/file_wrapper.c"
    wrapper = function_body(wrapper_path.read_text(encoding="utf-8"), "ksu_wrapper_open")
    if not re.search(
        r"ksu_create_file_wrapper\s*\(\s*orig_file\s*\).*?"
        r"if\s*\(\s*IS_ERR\s*\(\s*wrapper\s*\)\s*\)\s*\{\s*"
        r"filp_close\s*\(\s*orig_file\s*,\s*current->files\s*\)\s*;\s*"
        r"return\s+PTR_ERR\s*\(\s*wrapper\s*\)\s*;\s*\}\s*"
        r"//\s*The wrapper holds its own reference to orig_file\.\s*"
        r"fput\s*\(\s*orig_file\s*\)\s*;\s*"
        r"fp->private_data\s*=\s*wrapper\s*;",
        wrapper,
        re.S,
    ):
        fail("file-reference fix is not correctly placed after wrapper ownership is established")
    if wrapper.count("fput(orig_file)") != 1:
        fail("ksu_wrapper_open() must release exactly the temporary orig_file reference once")

    arm64_path = source / "kernel/hook/arm64/patch_memory.c"
    arm64 = arm64_path.read_text(encoding="utf-8")
    phys = function_body(arm64, "phys_from_virt")
    for macro, variable, physical in (
        ("pud_sect", "pud", "__pud_to_phys"),
        ("pmd_sect", "pmd", "__pmd_to_phys"),
    ):
        required = rf"#elif\s+defined\({macro}\)\s+if\s*\({macro}\(\*{variable}\)\)\s*\{{.*?return\s+{physical}\(\*{variable}\)"
        if not re.search(required, phys, re.S):
            fail(f"Linux 5.4 {macro} huge-page fallback is missing from phys_from_virt()")
    if "pr_debug(\"pgd of" not in phys:
        fail("ARM64 page-table diagnostics were not reduced to pr_debug")

    patch_text = function_body(arm64, "ksu_patch_text")
    if not re.search(
        r"ret\s*=\s*stop_machine\s*\(.*?\);\s*"
        r"if\s*\(\s*ret\s*\)\s*pr_err\s*\(.*?\);\s*return\s+ret\s*;",
        patch_text,
        re.S,
    ):
        fail("ARM64 patch failure must be reported after stop_machine() returns")

    marker = (source / "kernel/hook/tp_marker.c").read_text(encoding="utf-8")
    if "tp_marker: mark process" in marker or "tp_marker: unmark process" in marker:
        fail("high-frequency process-marking printk remains")
    bridge = (source / "kernel/hook/syscall_event_bridge.c").read_text(encoding="utf-8")
    if "hook_manager: unmark" in bridge:
        fail("routine hook-manager exec printk remains")
    dispatch = (source / "kernel/supercall/dispatch.c").read_text(encoding="utf-8")
    if "pr_warn_ratelimited(\"ksu ioctl: unsupported command" not in dispatch:
        fail("unsupported ioctl diagnostics are not rate-limited")

    changed = set(git(source, "diff", "--name-only").splitlines())
    staged = set(git(source, "diff", "--cached", "--name-only").splitlines())
    changed |= staged
    allowed = expected_paths | {MANAGER_FIX_PATH}
    if not expected_paths.issubset(changed):
        fail(f"expected BakaSU patch paths missing from diff: {sorted(expected_paths - changed)}")
    if changed - allowed:
        fail(f"unexpected BakaSU source paths changed: {sorted(changed - allowed)}")
    git(source, "diff", "--check")
    git(source, "diff", "--cached", "--check")


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] != "--source":
        raise SystemExit(f"usage: {sys.argv[0]} --source <KernelSU source directory>")
    source = Path(sys.argv[2]).resolve()
    if not source.is_dir() or not (source / ".git").exists():
        fail(f"BakaSU source is missing or is not a Git checkout: {source}")
    actual_ref = git(source, "rev-parse", "HEAD").strip()
    if actual_ref != BAKASU_REF:
        fail(f"BakaSU base is {actual_ref}, expected pinned {BAKASU_REF}")

    expected_paths: set[str] = set()
    patch_data: list[tuple[Path, set[str]]] = []
    for filename, expected_sha256, expected_patch_paths in PATCHES:
        patch_path = PATCH_ROOT / filename
        if not patch_path.is_file() or patch_path.is_symlink():
            fail(f"required regular patch file is missing: {patch_path}")
        payload = patch_path.read_bytes()
        actual_sha256 = hashlib.sha256(payload).hexdigest()
        if actual_sha256 != expected_sha256:
            fail(f"patch SHA-256 mismatch for {filename}: {actual_sha256}")
        paths = patch_paths(payload.decode("utf-8"))
        if paths != expected_patch_paths:
            fail(f"unexpected paths in {filename}: {sorted(paths)}")
        if any(path.startswith("security/") or path.startswith("kernel/feature/selinux_hide/") for path in paths):
            fail(f"security/SELinux behavior is out of scope for {filename}")
        dirty = git(source, "status", "--porcelain", "--", *sorted(paths)).strip()
        if dirty:
            fail(f"patch target already has local changes before backport ({filename}): {dirty}")
        patch_data.append((patch_path, paths))
        expected_paths |= paths

    base_file = source / "kernel/infra/file_wrapper.c"
    base_body = function_body(base_file.read_text(encoding="utf-8"), "ksu_wrapper_open")
    if "fput(orig_file)" in base_body:
        fail("pinned base already has the file-reference fix; review before applying")
    if "ksu_create_file_wrapper(orig_file)" not in base_body:
        fail("pinned base wrapper implementation differs from the reviewed source")

    for patch_path, _ in patch_data:
        patch = str(patch_path)
        check = subprocess.run(
            ["git", "-C", str(source), "apply", "--check", "--whitespace=error", patch],
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if check.returncode:
            fail(f"patch does not apply cleanly ({patch_path.name}): {check.stderr.strip()}")
        apply = subprocess.run(
            ["git", "-C", str(source), "apply", "--whitespace=error", patch],
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if apply.returncode:
            fail(f"could not apply {patch_path.name}: {apply.stderr.strip()}")

    check_result(source, expected_paths)
    print(f"BakaSU base pin: {actual_ref}")
    for patch_path, _ in patch_data:
        print(f"applied and verified: {patch_path.name}")
    print("BakaSU upstream fixes: scope, hashes, diff, file reference, ARM64 5.4 huge-page fallbacks, and post-stop_machine error reporting: PASS")


if __name__ == "__main__":
    main()
