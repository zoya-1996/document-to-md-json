"""Render Word documents locally into a stable, private review copy."""

import mmap
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

import pymupdf


_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
  <item oor:path="/org.openoffice.Office.Common/Filter/PDF/Export">
    <prop oor:name="ReduceImageResolution" oor:op="fuse"><value>false</value></prop>
    <prop oor:name="UseLosslessCompression" oor:op="fuse"><value>true</value></prop>
  </item>
  <item oor:path="/org.openoffice.Office.Common/Security/Scripting">
    <prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>
    <prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop>
  </item>
  <item oor:path="/org.openoffice.Office.Writer/Content/Update">
    <prop oor:name="Link" oor:op="fuse"><value>0</value></prop>
    <prop oor:name="Field" oor:op="fuse"><value>false</value></prop>
    <prop oor:name="Chart" oor:op="fuse"><value>false</value></prop>
  </item>
</oor:items>
"""


def _soffice():
    configured = os.environ.get("WORD_SOFFICE")
    if configured:
        binary = shutil.which(configured)
        if not binary:
            raise ValueError("WORD_SOFFICE 指向的 LibreOffice 命令不可执行")
        return binary
    # In a desktop runtime its override bin may follow a system install on PATH.
    runtime_bins = [entry for entry in os.get_exec_path()
                    if Path(entry).parts[-3:] == ("dependencies", "bin", "override")]
    python_root = Path(sys.executable).parent.parent
    if python_root.name == "python" and python_root.parent.name == "dependencies":
        runtime_bins.insert(0, str(python_root.parent / "bin" / "override"))
    for runtime_bin in runtime_bins:
        binary = shutil.which("soffice", path=runtime_bin)
        if binary:
            return binary
    binary = shutil.which("soffice") or shutil.which("libreoffice")
    if not binary:
        raise ValueError("Word 分页需要本地 LibreOffice。可用 WORD_SOFFICE 指定可执行文件，或用 Word 导出 PDF 后转换。")
    return binary


def _check_word(source):
    suffix = source.suffix.lower()
    if suffix == ".docx":
        try:
            with zipfile.ZipFile(source) as archive:
                manifest = archive.read("[Content_Types].xml")
                if b"wordprocessingml.document.main+xml" in manifest:
                    return
        except (zipfile.BadZipFile, KeyError, RuntimeError):
            pass
        raise ValueError("未找到可读取的 Word DOCX 正文；加密文件请先另存为无密码 DOCX 或 PDF")
    if suffix == ".doc":
        with source.open("rb") as stream:
            if stream.read(8) == bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1"):
                with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as content:
                    # The binary Word 97–2003 format has a WordDocument CFB stream.
                    name = "WordDocument\0".encode("utf-16le")
                    entry = name.ljust(64, b"\0") + len(name).to_bytes(2, "little") + b"\x02"
                    if content.find(entry) >= 0:
                        return
        raise ValueError("此文件不是可读取的二进制 Word DOC；请在原应用中另存为 DOCX 或 PDF")
    raise ValueError("Word 输入需要 .doc 或 .docx")


def render_word(source, destination, structure_docx=None):
    """Publish a verified PDF and optionally a DOCX structure copy for a binary DOC."""
    source = Path(source).resolve()
    destination = Path(destination).absolute()
    sidecar = Path(structure_docx).absolute() if structure_docx is not None else None
    if source == destination.resolve() or destination.suffix.lower() != ".pdf":
        raise ValueError("Word 渲染输出需要单独的 PDF 路径")
    if sidecar is not None and (source.suffix.lower() != ".doc" or sidecar.suffix.lower() != ".docx"):
        raise ValueError("结构副本是从旧版 DOC 生成的 DOCX")
    destination.parent.mkdir(parents=True, exist_ok=True)
    binary = _soffice()
    with tempfile.TemporaryDirectory(prefix=".word-render-", dir=destination.parent) as temp:
        job = Path(temp)
        original = job / ("input" + source.suffix.lower())
        shutil.copyfile(source, original)
        _check_word(original)
        profile = job / "profile"
        (profile / "user").mkdir(parents=True)
        (profile / "user" / "registrymodifications.xcu").write_text(_PROFILE, encoding="utf-8")
        env = dict(os.environ, XDG_CACHE_HOME=str(job / "cache"), XDG_CONFIG_HOME=str(job / "config"))
        if sys.platform == "darwin":
            env.update(TMPDIR="/private/tmp", TMP="/private/tmp", TEMP="/private/tmp")
        command = [binary, "-env:UserInstallation=" + profile.as_uri(), "--headless", "--norestore",
                   "--nodefault", "--nofirststartwizard"]
        conversions = [("pdf:writer_pdf_Export", job / "input.pdf")]
        if sidecar:
            conversions.append(("docx:Office Open XML Text", job / "input.docx"))
        for export_filter, output in conversions:
            try:
                result = subprocess.run([*command, "--convert-to", export_filter, "--outdir", str(job),
                                         str(original)], cwd=job, env=env, stdin=subprocess.DEVNULL,
                                        capture_output=True, timeout=180)
            except subprocess.TimeoutExpired as exc:
                raise ValueError("本地 Word 渲染超时；可在原应用中导出 PDF 后继续") from exc
            if result.returncode or not output.is_file() or not output.stat().st_size:
                raise ValueError(f"本地 LibreOffice 未能生成 {output.suffix}（退出码 {result.returncode}）；请确认原文件可正常打开且无需密码")
        with pymupdf.open(job / "input.pdf") as pdf:
            if not pdf.is_pdf or pdf.needs_pass or pdf.page_count == 0:
                raise ValueError("Word 渲染结果不是可读取的分页 PDF")
        if sidecar:
            _check_word(job / "input.docx")
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            os.replace(job / "input.docx", sidecar)
        os.replace(job / "input.pdf", destination)
    return destination
