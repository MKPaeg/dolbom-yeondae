"""Archive administrator uploads and prepare editable, unindexed evidence."""

import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
import textwrap
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile
import zlib


MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_TEXT_BYTES = 8 * 1024 * 1024
MAX_UNITS = 200
MAX_CHUNKS = 500
SUPPORTED = {".pdf", ".hwp", ".hwpx"}


def pdf_text(path):
    command = shutil.which("pdftotext")
    if not command:
        raise ValueError("PDF 추출 도구가 설치되어 있지 않습니다.")
    output = subprocess.run([command, "-enc", "UTF-8", "-layout", "-l", str(MAX_UNITS + 1),
                             str(path), "-"], capture_output=True, timeout=30, check=True).stdout
    pages = output.decode("utf-8").removesuffix("\f").split("\f")
    if len(output) > MAX_TEXT_BYTES or len(pages) > MAX_UNITS:
        raise ValueError("PDF가 추출 한도를 초과했습니다. 문서를 나누어 올려 주세요.")
    return [(f"PDF {i}쪽", page) for i, page in enumerate(pages, 1)]


def hwpx_text(path):
    sections = []
    with ZipFile(path) as archive:
        members = [entry for entry in archive.infolist()
                   if re.fullmatch(r"Contents/section\d+\.xml", entry.filename)]
        if not members:
            raise ValueError("HWPX 본문 구역을 찾지 못했습니다.")
        if len(members) > MAX_UNITS or sum(entry.file_size for entry in members) > MAX_TEXT_BYTES:
            raise ValueError("HWPX 본문이 추출 한도를 초과했습니다.")
        for entry in sorted(members, key=lambda member: int(re.findall(r"\d+", member.filename)[0])):
            raw = archive.read(entry)
            if b"<!DOCTYPE" in raw.replace(b"\0", b""):
                raise ValueError("문서 유형 선언이 포함된 HWPX는 추출할 수 없습니다.")
            content = []
            for _, element in ElementTree.iterparse(BytesIO(raw), events=("end",)):
                name = element.tag.rsplit("}", 1)[-1]
                if name == "t":
                    content.append("".join(element.itertext()))
                elif name == "p":
                    content.append("\n")
                    element.clear()
            sections.append((entry.filename, "".join(content)))
    return sections


def hwp_paragraph(raw):
    text = bytearray()
    cursor = 0
    while cursor + 2 <= len(raw):
        code, = struct.unpack_from("<H", raw, cursor)
        if code >= 32:
            text.extend(raw[cursor:cursor + 2])
        elif code in (9, 10, 13, 24, 30, 31):
            replacement = {9: "\t", 10: "\n", 13: "\n", 24: "-", 30: " ", 31: " "}[code]
            text.extend(replacement.encode("utf-16-le"))
        # Single-WCHAR controls use 2 bytes, while inline and extended controls use 16.
        cursor += 16 if code in (*range(1, 10), *range(11, 13), *range(14, 24)) else 2
    return text.decode("utf-16-le", errors="replace").strip()


def hwp_section(data):
    cursor = 0
    while cursor < len(data):
        header, = struct.unpack_from("<I", data, cursor)
        cursor += 4
        size = header >> 20
        if size == 0xfff:
            size, = struct.unpack_from("<I", data, cursor)
            cursor += 4
        end = cursor + size
        if end > len(data):
            raise ValueError("HWP 문단 레코드가 손상되었습니다.")
        if header & 0x3ff == 67:
            yield hwp_paragraph(data[cursor:end])
        cursor = end


def hwp_text(path):
    try:
        import olefile
    except ImportError as exc:
        raise ValueError("HWP 5.0 추출 모듈이 설치되어 있지 않습니다.") from exc
    sections = []
    remaining = MAX_TEXT_BYTES
    with olefile.OleFileIO(path) as archive:
        header = archive.openstream("FileHeader").read(40)
        if not header.startswith(b"HWP Document File") or len(header) < 40 or header[35] != 5:
            raise ValueError("HWP 5.0 문서만 자동 추출할 수 있습니다.")
        flags, = struct.unpack_from("<I", header, 36)
        if flags & 0b110:
            raise ValueError("암호화 또는 배포용 HWP 본문은 자동 추출할 수 없습니다.")
        members = sorted((parts for parts in archive.listdir()
                          if len(parts) == 2 and parts[0] == "BodyText"
                          and re.fullmatch(r"Section\d+", parts[1])),
                         key=lambda parts: int(parts[1][len("Section"):]))
        if not members or len(members) > MAX_UNITS:
            raise ValueError("HWP 본문 구역을 찾지 못했거나 추출 한도를 초과했습니다.")
        for member in members:
            data = archive.openstream(member).read(MAX_TEXT_BYTES + 1)
            if flags & 1:
                inflater = zlib.decompressobj(-15)
                data = inflater.decompress(data, remaining + 1)
                if not inflater.eof:
                    raise ValueError("HWP 압축 본문이 손상되었거나 추출 한도를 초과했습니다.")
            remaining -= len(data)
            if remaining < 0:
                raise ValueError("HWP 본문이 추출 한도를 초과했습니다.")
            sections.append(("/".join(member), "\n".join(p for p in hwp_section(data) if p)))
    return sections


def make_chunks(sections):
    chunks = []
    for locator, text in sections:
        lines = [" ".join(line.split()) for line in text.splitlines()]
        for part, content in enumerate(textwrap.wrap("\n".join(lines), width=1000,
                                                      replace_whitespace=False), 1):
            if content.strip():
                chunks.append({"number": len(chunks) + 1, "locator": f"{locator} · 발췌 {part}",
                               "body": content.strip()})
            if len(chunks) > MAX_CHUNKS:
                raise ValueError("추출 단락이 너무 많습니다. 문서를 나누어 올려 주세요.")
    return chunks


class SourceDrafts:
    def __init__(self, root):
        self.root = root

    def get(self, draft_id):
        path = self.root / draft_id / "draft.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def list(self):
        return [{"id": draft["id"], "filename": draft["filename"]} for path in sorted(
            self.root.glob("*/draft.json"), key=lambda item: item.stat().st_mtime, reverse=True
        ) if (draft := self.get(path.parent.name))]

    def upload(self, filename, data):
        filename = Path(filename.replace("\\", "/")).name
        extension = Path(filename).suffix.lower()
        if extension not in SUPPORTED or len(filename) > 255 or any(ord(c) < 32 for c in filename):
            raise ValueError("파일 이름과 PDF, HWP, HWPX 형식을 확인하세요.")
        signatures = {".pdf": b"%PDF-", ".hwp": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", ".hwpx": b"PK\x03\x04"}
        if not data.startswith(signatures[extension]):
            raise ValueError("파일 내용과 확장자가 일치하지 않습니다.")
        draft_id = hashlib.sha256(data).hexdigest()
        existing = self.get(draft_id)
        if existing:
            return existing
        self.root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.root) as tmp:
            staging = Path(tmp) / "stage"
            staging.mkdir()
            source = staging / ("original" + extension)
            source.write_bytes(data)
            extractor = {".pdf": pdf_text, ".hwp": hwp_text, ".hwpx": hwpx_text}[extension]
            warning = None
            try:
                chunks = make_chunks(extractor(source))
            except ValueError as exc:
                chunks, warning = [], str(exc)
            except (OSError, RuntimeError, struct.error, zlib.error, BadZipFile,
                    ElementTree.ParseError, subprocess.SubprocessError):
                chunks, warning = [], "문서에서 텍스트를 추출하지 못했습니다."
            if not chunks:
                warning = warning or "텍스트가 없습니다. 스캔 문서라면 원문을 확인해 검토용 본문을 직접 입력하세요."
                chunks = [{"number": 1, "locator": "", "body": ""}]
            draft = {"id": draft_id, "filename": filename, "extension": extension,
                     "chunks": chunks, "warning": warning}
            (staging / "draft.json").write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
            try:
                staging.rename(self.root / draft_id)
            except OSError:
                concurrent = self.get(draft_id)
                if concurrent is None:
                    raise
                return concurrent
        return draft
